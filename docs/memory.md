# AIIX Memory

Memory lets the agent carry knowledge about the user and its own past work across
sessions. This document is the design for the five memory classes, their register
and recall rules, and the implementation status of each part.

## 1. Principles

- **Independent of sessions.** One memory file is shared by every session in a
  workspace: `<workspace>/memory.json` by default, or the file chosen with
  `aiix --load_memory <path>` / `aiixc --load_memory <path>` (a folder means its
  `memory.json`). The file is portable; items hold no session ownership,
  timestamp, or ID. A `ref` is a lookup pointer only.
- **Five classes, each a strict sliding window.** Every class is a fixed-size queue,
  most recent first. Registering an item puts it at the top: an item with the same
  key is replaced (that is how an update lands), and a new item pushes the oldest
  out once the class is full. Recalling an item moves it to the top. There is no
  pinning; restating something moves it back to the top.
- **Each class can be switched off.** `core.memory.<class>.enabled` and `.capacity`
  in `config.json`. A disabled class neither registers nor recalls. The
  session-level `enable_memory` stays the master switch (always off for
  subagents). Settings live in config, never in the memory file, so the file stays
  portable.
- **Exclusive writer.** One session at a time holds the write lease for a memory
  file; every other session, in this or another process, reads only, and its
  recalls do not reorder queues.
- **Marked as historical.** Every memory block and search result says it comes
  from earlier conversations and may have changed; the agent confirms with the user
  when it matters.
- **Prompt-stable.** Classes that live in the prompt are fixed at a session's first
  inference so the system prompt stays stable for prompt caching. Memory
  registered later reaches the next session.

## 2. File format

```json
{
  "conversation": [{"title": "...", "abstract": "...", "ref": "sess_x#topic_y"}],
  "experience":   [{"situation": "...", "lesson": "..."}],
  "key_info":     [{"text": "...", "when": "..."}],
  "terms":        [{"term": "ACE", "means": "...", "ref": "..."}],
  "behavior":     [{"text": "..."}]
}
```

Each list is most recent first. Empty classes and empty optional fields (`when`,
`ref` on terms) are omitted. Malformed items, unknown classes, and duplicate keys
are skipped on load.

| Class | Key (replace on match) | Default capacity |
| --- | --- | --- |
| `conversation` | `ref` | 20 |
| `experience` | `situation` (case-insensitive) | 50 |
| `key_info` | `text` (case-insensitive) | 50 |
| `terms` | `term` (case-insensitive) | 100 |
| `behavior` | `text` (case-insensitive) | 30 |

## 3. The five classes

### 3.1 Latest conversation (`conversation`)

The abstract of a recent conversation topic and where to find it, so the agent knows
what the user last worked on with it.

- **Register.** When a topic folds (pivot or return), store the topic engine's
  existing title and abstract with `ref = <session_id>#<topic_id>`. No extra model
  call; a topic that never held a message is skipped. When a session ends, a
  topic-engine session records its active topic the same way, and a normal-engine
  session has the messages since its last record summarized with the topic-close
  prompt, with `ref = <session_id>@<first_info_id>..<last_info_id>`. A stretch with
  fewer than two user messages, or a failed summary, records nothing. The session's
  `memory_conversation_through` metadata marks where the last record ended, so each
  stretch is recorded once. A reopened topic updates its item and moves it to the
  top.
- **Session end.** A session ends when another session of the same process takes
  the write lease (create or resume), when it is stopped, and when the orchestrator
  shuts down; shutdown waits up to 15 seconds for the record. Frontends create or
  resume a session only at startup, so in practice shutdown is the usual trigger.
  The ending session may already have handed the lease on, so its record is written
  under *process* authority: allowed while any session of this process holds the
  lease, never into a file another process holds.
- **Recall.** Abstracts from *other* sessions are in the prompt as "Recent
  conversations". To read a topic's actual context the agent calls
  `recall_context(ref)`, which needs the user's agreement through the tool
  confirmation flow, once per recalled session per current session (approvals are
  kept for the life of the process). A successful recall moves the item to the top.
  If the referenced session, topic, or message range no longer exists, the tool
  returns the error `context is removed`; a `ref` from a memory file loaded from
  another workspace resolves the same way. A ref into the current session is
  refused, since that context is already present. The transcript is capped at
  24,000 characters, keeping the opening third and the closing rest.

### 3.2 Experience (`experience`)

Lessons the agent learned while doing work: notes worth keeping after finishing a
small task, and failures or issues it met. Not the user's problems; those are
conversation memory.

- **Register.** After finishing a small task, or after a failure once the agent has
  worked out *why* it failed. A workaround is optional; a diagnosed failure without
  one is still recorded. Transient errors and bugs in the project being worked on
  are not experience.
- **Recall.** Only by search: `memory_search("experience", query)` before
  non-trivial work or after a failure. The memory worker matches the query against
  the queue; hits move to the top. Experience is never injected wholesale.

### 3.3 Key information (`key_info`)

Decisions the user made when the agent asked, instructions for specific tasks, and
personal details the user wants kept. `when` names the kind of task an item applies
to.

- **Register.** The user answers a question the agent asked with a decision, gives
  a standing instruction for a kind of task, or states information to keep.
  Credentials are never stored. A contradicting decision replaces the old one.
- **Recall.** Only by search: when the agent needs information it does not have, it
  searches key information first and asks the user only if nothing is found. Hits
  move to the top.

### 3.4 Terms (`terms`)

Words, jargon, and acronyms whose meaning differs from what the agent would assume,
or that the user coined. `ref` optionally records where the term was defined.

- **Register.** The user defines a term, corrects the agent's reading of one, or
  keeps using an unfamiliar token whose meaning is clear from context. A
  redefinition replaces the meaning.
- **Recall.** Only by search: when the agent is unsure what a word means, it
  searches terms before asking for clarification. An exact term match answers
  directly; the memory worker handles fuzzy matches. Hits move to the top; `ref`
  lets the agent recall the defining context.

### 3.5 Behavior (`behavior`)

The user's preferences about how the agent works.

- **Register.** The user gives feedback about how the agent works rather than about
  the task, or states a working preference. A contradicting preference replaces the
  old one.
- **Recall.** Every enabled item is rendered into the prompt's behavior section
  (block source `memory:behavior`, next to the behavior guide), not among memory
  notes, fixed per session. Inclusion is not a recall; restating a preference
  moves it to the top.

## 4. Registration and recall machinery

- **The agent decides, the memory worker writes.** The main agent calls
  `memory_register(class, note)` when its behavior prompt's register rules apply.
  The note may be rough. The memory worker, running on the session's model, turns
  the note into the class's item shape, compares it against the queue (add, update,
  or skip), strips anything that looks like a credential, and writes it. It runs
  off the agent's turn, so registration never slows or fails a turn.
- **Search.** `memory_search(class, query)` is answered by the same worker: an
  exact key match first, then a model match over the class queue.
- **Code backstops.** Topic close registers conversation memory deterministically,
  and the memory candidates its summary marked are filed through the worker (add,
  update, or reject); each candidate's status records the outcome, and a candidate
  whose lease moved on stays pending for `TopicService.promote_candidate_memories`.
- **Failure sweep.** After each completed main-agent turn, `ExperienceSweeper`
  checks that turn's tool results. A failure is a result with `success: false` or a
  non-zero `return_code`, except memory tools and calls the user rejected. When one
  failed and the agent registered no experience itself during the turn, the worker
  reads the turn (12,000 characters, keeping its start and end, failures marked
  FAILED) through `internal/memory_experience_sweep` and records at most three
  lessons, only where the cause was identified. Turns without a failure cost no
  model call.
- **Subagent turns.** Subagent work is swept too, but a subagent never writes
  memory. At the end of each completed subagent turn, before its result reaches the
  main agent, one worker call *extracts* that turn's lessons without consulting the
  queue (none for a turn without a failure). They are saved in the subagent's own
  agent record (`metadata.memory_pending_lessons`), so they are durable and stay
  with the work that taught them. Right before the main agent's next model call,
  once no subagent of the session is still running, its loop waits (up to 60
  seconds) while one worker call files every pending lesson against the
  experience queue as it is then, through `internal/memory_experience_file` (add,
  merge into an existing item, or leave out); the pending lists are then cleared.
  A subagent counts as running until its last turn ended `completed`, `failed`, or
  `interrupted`, or its runtime is no longer live. Every write from subagent work
  therefore happens in the main agent's loop, serialized with all other memory
  writes on the worker. Model calls: one per subagent turn that met a failure,
  plus one for the whole batch. While the batch is filed, frontends show a
  glowing "learnt some lessons and integrating them into memory..." line,
  replaced by a green "Memory integration done." when it finishes
  (`signal.memory.integration`). The main agent's `enable_memory` switch and model
  govern its subagents' sweeps; a subagent's own config always has memory off.
- **Ownership.** The memory tools run in one shared `MemoryRuntime` per
  orchestrator, like `internet_access`. It admits only a session's main agent;
  subagents are never shown the tools, and a session with `enable_memory` off is
  not either. `MemoryToolService` owns the background registration queue.
- **Search order.** An exact term match answers `terms` without a model call;
  otherwise the worker matches over the numbered class queue; if the model call
  fails, a lexical overlap match is used. An empty class answers without a call.
- **Timing.** `memory_register` returns `queued` once its checks pass; the note is
  filed in the background, so a search in the same breath may not see it yet.
  Pending notes are dropped at shutdown rather than waited on.

## 5. Write lease

The lease is recorded beside the memory file in `<memory file>.lock` as
`{"pid": ..., "session_id": ...}`.

- The orchestrator claims the lease for a session when it creates or resumes it, so
  the frontend's current session occupies the memory file. Within one process the
  lease moves to the session claimed last. Stopping a session releases its lease,
  and shutdown releases the process's lease.
- A lease held by another live process leaves this process read-only. A lease
  whose process has exited is stale and is taken over by the next claim.
- Writes (`register`, `touch`, candidate promotion) check the lease and are refused
  without it. Reads always work. The one exception is an ending session's
  conversation record, written under process authority (§3.1).

## 6. Open issues

- **Subagents that do not finish normally.** Only completed subagent turns are
  extracted for lessons. A subagent that fails, is interrupted, or crashes is
  skipped, although those runs may hold the most useful lessons. This belongs to a
  wider subagent diagnostics topic, outside memory: the parent should see each
  subagent's real end state (completed, failed, interrupted, crashed), be told when
  one did not finish normally, and be able to inspect that subagent's context.
  Deferred; to be designed separately.

## 7. Status

| Part | Status |
| --- | --- |
| Shared memory file, `--load_memory`, minimal per-class format | Done |
| Sliding queues, per-class switches and capacities (`core.memory`) | Done |
| Exclusive write lease | Done |
| Behavior rendered in the behavior section; conversation abstracts in the prompt | Done |
| Topic-fold candidates promoted into `behavior` / `key_info` | Done (filed through the worker at fold) |
| Keyword-heuristic capture | Removed |
| Phase 2: shared memory runtime, `memory_register`, `memory_search` (experience, key info, terms) | Done |
| Phase 3: conversation registration at topic close / session end, `recall_context` | Done |
| Phase 4: turn-end failure sweep | Done |
| Live memory-file viewer (`/debug.memory.show`) | Done |

Code: `src/aiix/domain/memory.py` (items and queues), `src/aiix/config/memory_settings.py`
(`core.memory`), `src/aiix/storage/filesystem.py` (`FilesystemMemoryRepository`,
file and lease), `src/aiix/runtime/memory.py` (`SimpleMemoryService`), and prompt
placement in `src/aiix/runtime/agentic_context_engineering.py`, tools and worker in
`src/aiix/runtime/memory_tools.py`, the runtime in `src/aiix/runtime/runtime_modules.py`
(`MemoryRuntime`) and `src/aiix/orchestration/orchestrator.py`, prompts
`behaviors/memory.md`, `internal/memory_register.md`, `internal/memory_search.md`;
conversation recording, candidate filing, `recall_context`, and its approval policy
in `src/aiix/runtime/memory_conversation.py`, with the fold listener on
`TopicService`; the failure sweep in `src/aiix/runtime/memory_experience.py` with
`internal/memory_experience_sweep.md`, fed by `AgentRuntime`'s `turn_observer`
(main and subagent engines) and `before_inference` (main engine), and
`internal/memory_experience_file.md` for filing subagent lessons.
The developer viewer is `src/aiix_interface/viewers/memory.py` and `memory.html`.
Tests: `scripts/test_memory_store.py`, `scripts/test_memory_tools.py`,
`scripts/test_memory_conversation.py`, `scripts/test_memory_experience.py`,
`scripts/test_memory_viewer.py`.
