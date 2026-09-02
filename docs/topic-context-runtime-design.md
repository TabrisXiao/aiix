# Topic Context Frame and Topic Agent Runtime — Design

This document turns the idea in `topic-context-design-and-workflow.md` into a concrete
design against the current source tree (`docs/aiix.md`, `src/aiix/**`). It defines:

1. the durable **topic context frame** — how topic nodes, edges, and membership are
   stored and how a model-facing context is assembled from them;
2. the **turn workflow** — the two-stage classify/respond pipeline, transitions,
   correction, and bookkeeping;
3. a **new agent runtime type**, `TopicAgentRuntime`, that executes this workflow
   inside the existing runtime shell without adding a parallel route.

Everything here is written to be implementable as a hard cutover per subsystem, in
phases, with the repository's existing invariants preserved (§13 lists them
explicitly).

---

## 1. Scope and non-goals

In scope:

- Topic graph state for the **main agent transcript of one session**. Topics
  partition the main conversation; the graph never spans sessions.
- A per-turn classification stage (CONTINUE / PIVOT / RETURN / ROLLBACK).
- Context assembly that exposes: the active topic's thread, a folded-topic index,
  and recent-results summaries.
- Agent tools `topic_expand`, `topic_close`, `topic_return`.
- Usage logging, reference scoring, edge weighting, pruning policy.

Out of scope (explicitly, for now):

- Subagent transcripts. A subagent is already an isolated context whose compact
  completion is the only thing that crosses back (`docs/aiix.md` §7); that *is* a
  fold. Topic structure inside a subagent adds nothing.
- Cross-session topic linking and global memory graphs. The `candidate_memories`
  metadata (§4.2) is the designed hand-off point to the future memory system.
- Embedding-based similarity. The repository has no vector store and the configured
  providers are chat adapters only. The similarity signal ships as a pluggable
  interface with a lexical default (§10.2).

---

## 2. Where the idea lands in the current architecture

| Idea-doc concept | Existing mechanism it maps onto |
| --- | --- |
| Topic node with conversation + summary | New `topics` section in `session.json` holding **membership views over the existing flat `MessageRecord` transcript** — message storage is unchanged |
| Fold / unfold | Filtering in conversation assembly (`AgentRuntime._build_conversation`) plus prompt blocks from the context frame |
| Indexed abstract list in the prompt | New `InstructionBlock` kinds emitted through `AgenticContextEngineer` (`src/aiix/runtime/agentic_context_engineering.py`), same channel the workflow module uses for its guardrail block |
| Stage-1 classification | Same pattern as `AgentTriageService` (`src/aiix/runtime/triage.py`): main model + tailored `internal/` prompt + strict JSON + safe fallback, called through `ModelGateway.complete_for_session` |
| Three-part close summary | Same pattern as the subagent final-answer parser (`subagent.py:_parse_final_answer`) and `summary_budget` in `AgentArea` |
| `expand_topic` etc. as tools | Ordinary `ToolDefinition`s executed through the existing inversion path (agent → `RuntimeToolGateway` → shared `ShellExecutionRuntime` → handler) |
| The runtime that drives it | A new engine class `TopicAgentRuntime(AgentRuntime)` hosted by the **same** session-lifetime `agent` runtime kind and `RuntimeObject` wrapper |
| Narrated pivots, cheap rollback | Stage-2 guidance block + a ROLLBACK classifier action that only rewrites membership metadata |

Two prior art notes that shaped decisions below:

- `SessionRecord`'s docstring already says "one backend session/**topic**". This
  design does not fight that: a session remains the outer container; topics are the
  *internal* structure of its main conversation. Multi-topic sessions are exactly
  the sessions that today accumulate a bloated flat thread.
- The official `workflow` module proves the pattern "durable graph + context block +
  namespaced tools + driver runtime" works inside this architecture. Topics differ in
  one decisive way: they must also change **which messages** reach the model, and a
  module context provider can only *add* instruction blocks
  (`ModuleContextRequest` exposes messages read-only). That is why topic context is
  a **core context mode**, not a feature module (§7.1).

---

## 3. Design decisions (summary)

- **D1 — Membership as a view, not a move.** Messages stay exactly where they are
  today: ordered, append-only, per-agent, inside `session.json`. A topic owns
  ordered *segments* of `info_id`s. Fold/unfold/rollback are metadata operations;
  no message is ever rewritten, re-parented, or deleted. This is what makes
  rollback "cheap" in practice and keeps replay/recovery semantics intact.
- **D2 — One ACTIVE topic per session, always.** The active topic owns an open
  segment; every message saved to the main transcript joins it. Zero-topic states
  exist only before the first turn and are repaired on hydrate (§11.5).
- **D3 — Classification happens once per turn, at the top, before the input is
  persisted.** Mid-turn drained instructions are continuations by construction
  (§6.5). The response loop's stale-response discard, yields, and cancellation
  checkpoints are untouched.
- **D4 — Transitions may only occur at turn boundaries or at tool boundaries.**
  Both points sit *between* complete persisted provider turns, so every topic's
  thread is always a valid provider conversation (§5.4).
- **D5 — The new runtime type is an engine, not a new runtime kind.** The session
  host kind stays `agent` (`SESSION_HOST_RUNTIME_KINDS`), so the orchestrator,
  registry, scheduler, recovery, and ports are byte-for-byte unchanged. What is new
  is the engine class the wrapper hosts (§7).
- **D6 — Every stage-1 decision is persisted in a decision log.** This gives
  observability, cheap debugging, and a deterministic replay path that does not
  need to re-run classifier inference (§11.6).
- **D7 — Summaries have revisions and a stale flag.** A folded topic that gains
  content (rollback salvage, re-fold after RETURN) is marked stale and re-summarized
  on its next close, not eagerly.
- **D8 — Topic state lives inside `session.json`.** Sessions are self-contained
  files with one lock; topic mutations are read-modify-writes of the same record and
  must sit under the same `SessionService` lock (§4.4). Schema bumps to v11 as a
  hard cutover, consistent with the repository's no-migration rule.
- **D9 — Oversized topics are subdivided, never truncated.** When a topic's thread
  outgrows its budget, a re-classification pass regroups it into a structural
  parent node with subtopic children (§6.7). Full-thread restoration on RETURN
  (decision Q4) stays honest because subdivision bounds what "full" can be.

---

## 4. Durable data model (the context frame at rest)

### 4.1 Placement

`SessionRecord` gains one new field, serialized as a `topics` object; schema version
becomes 11 (`SESSION_SCHEMA_VERSION` in `src/aiix/domain/models.py`).

```jsonc
"topics": {
  "frame_version": 1,
  "active_topic_id": "top_4f2a9c",
  "nodes": { "<topic_id>": { /* TopicNode, §4.2 */ } },
  "edges": [ /* TopicEdge, §4.3 */ ],
  "decisions": [ /* bounded decision log, §6.1 */ ]
}
```

The section is absent for sessions running `context_mode: "linear"` (the default).
Topic structure applies to the **main agent transcript only** (`main_runtime_id`);
child `AgentRecord`s never carry segments.

### 4.2 `TopicNode`

```jsonc
{
  "topic_id": "top_4f2a9c",           // "top_" + 6-12 hex, unique per session
  "title": "Schema validation",        // short, display + model-facing
  "abstract": "Choosing and wiring a schema-validation approach for the pipeline.",
  "status": "active",                  // active | folded | archived
  "completion": "in_progress",         // in_progress | done
  "origin": "pivot",                   // triage | pivot | return | recovery | subdivide
  "created_at": "...", "updated_at": "...",

  // D1: ordered, non-overlapping views over the main transcript.
  // last_info_id == null means "open through the current end of the transcript"
  // and is only legal on the ACTIVE topic's final segment.
  // Empty ([]) only on a structural parent created by subdivision (§6.7).
  "segments": [
    {"first_info_id": "info_ab...", "last_info_id": "info_cd..."},
    {"first_info_id": "info_ef...", "last_info_id": null}
  ],

  // Three-part summary, produced at close (agent-authored or internal summarizer).
  "summary": {
    "goal": "", "approach": "", "results": "",
    "revision": 0, "stale": false, "updated_at": null
  },

  // Intrinsic node properties only — relationships live on edges (idea doc §3).
  "stats": {
    "revisit_count": 0,               // times this node was RETURNed to
    "expansion_count": 0,             // times topic_expand fetched it
    "weighted_reference_score": 0.0   // §10.3
  },
  "usage_log": [                       // bounded ring (default keep 20)
    {"at": "...", "turn_signature": "sig_...", "event": "expand|return|mention",
     "trigger": "why it was retrieved (classifier/tool-supplied, <=200 chars)",
     "used": null}                     // null until use-attribution runs (§10.3)
  ],
  "exclusion_note": null,              // set when a direction was rejected; the
                                       // one-liner that survives pruning
  "candidate_memories": [              // validated before promotion, never auto-committed
    {"content": "...", "kind": "preference|behavior|fact", "status": "candidate"}
  ]
}
```

Size discipline: `abstract` ≤ `abstract_max_chars` (default 240); each summary part
bounded by `topic_summary_budget` (default 2400 chars total, mirroring
`AgentArea.summary_budget` semantics); `usage_log` and `decisions` are bounded rings.
Messages dominate `session.json` size already; topic metadata is noise by comparison.

### 4.3 `TopicEdge`

```jsonc
{
  "source": "top_b...",               // directed: source --kind--> target
  "target": "top_a...",               // "B subtask_of A" => source=B, target=A
  "kind": "subtask_of",               // subtask_of | relates_to | blocked_by
  "strength": 0.7,                     // 0..1, recomputed from signals (§10.2)
  "signals": {"explicit": 2, "functional": 1, "lexical": 0.31},
  "updated_at": "..."
}
```

At most one edge per `(source, target, kind)`; repeated links increment signal
counters and re-derive `strength`. Deleting a node deletes its edges — that is the
entire cleanup a rollback needs (D1).

### 4.4 Validation and ownership

`SessionRecord.from_dict` enforces referential integrity only (fail-fast, like the
existing agent/parent checks):

- `active_topic_id` names an existing node with `status="active"`, and it is the
  only active node;
- segment `info_id`s exist in the main transcript, segments are ordered and
  non-overlapping across all nodes, only the active node's final segment is open,
  and a zero-segment node is legal only as a folded subdivision parent (§6.7);
- edges reference existing nodes; no self-edges.

Everything *repairable* (uncovered messages, missing active node after a crash) is
fixed by `TopicService` on hydrate, not rejected at parse time (§11.5).

All mutations run under the existing per-session `SessionService` lock. Concretely,
`SessionService` gains a small set of guarded primitives (same `guarded` discipline
as `save_message`):

```python
class SessionService:
    def get_topic_state(self, session_id) -> TopicState            # read snapshot
    def mutate_topic_state(self, session_id, mutator) -> TopicState # RMW under lock
    # save_message / save_messages / save_message_once additionally extend the
    # active topic's open segment when the session runs context_mode="topic"
    # and the target runtime is main_runtime_id.
```

The message-save hook is the linchpin of D2: topic membership is assigned by the
**single writer that already owns message persistence**, atomically with the append,
so a message can never exist unassigned except across a crash window (repaired per
§11.5). Higher-level topic behavior lives in `TopicService`
(`src/aiix/orchestration/topic_service.py`), which composes these primitives; it
never holds its own lock.

---

## 5. The model-facing context frame (the frame in flight)

### 5.1 `TopicContextFrame`

A per-inference, in-memory dataclass produced by `TopicContextComposer`
(`src/aiix/runtime/topic_context.py`) and consumed by `AgenticContextEngineer`:

```python
@dataclass(frozen=True, slots=True)
class TopicContextFrame:
    active_topic_id: str
    thread_message_ids: tuple[str, ...]        # info_ids visible in the thread
    blocks: tuple[InstructionBlock, ...]       # topic_index / topic_results / topic_guidance
```

`AgenticContextEngineer.prepare_context` gains one optional parameter,
`frame: TopicContextFrame | None = None`. ACE stays the **single prompt-producing
boundary** (docs/aiix.md §10): the composer never renders provider prompts, it hands
ACE ordered blocks, and ACE splices them into its existing chain:

1. `working_area` prompt
2. `behavior_guide` prompt
3. user `injection_note`s (user system prompt, fallback prompt)
4. **`topic_index`** — the folded-topic index (new kind)
5. **`topic_results`** — recent-results summaries (new kind)
6. **`topic_guidance`** — per-turn stage-1 outcome + narration instruction (new kind)
7. memory blocks, module blocks (unchanged)
8. `tool_instructions` (unchanged)

`CanonicalInferenceContext` needs no schema change — `InstructionBlock.kind` is
already free-form and serialized as-is, so the canonical dump
(`inference_context.py`) shows the frame with full provenance for free.

### 5.2 Thread selection

The thread is the active topic's segments resolved against the transcript, in
transcript order, plus any not-yet-covered tail (safety net; normally empty):

```
messages(main agent) ──filter by segments(active)──▶ canonical thread
```

Uniqueness validation in `CanonicalInferenceContext` holds trivially (subset).
`InformationMetadata.parent_id` may point at a message outside the view; nothing
validates parents inside the context, and lineage remains intact in storage. No
change to `MessageRecord`. Subdivision (§6.7) bounds how large any single node's
thread can grow, which is what lets RETURN always restore a full thread
(decision Q4) with no truncation cap.

### 5.3 Block content

**`topic_index`** (bounded: `index_max_entries`, default 24, importance-ordered by
`weighted_reference_score` then recency; archived nodes excluded, summarized as one
count line):

```
OTHER TOPICS (folded — retrieve with topic_expand(topic_id) only when needed):
[top_9d01] done — Data pipeline: ingestion design for the analytics pipeline.
[top_4f2a] in_progress — Schema validation: choosing a validation approach.
(+3 archived topics not listed)
```

**`topic_results`** — full three-part summaries of topics closed within the last
`results_window_turns` turns (default 6) that have an edge to the active topic.
This is the "B's results arrive when you resume A" channel from the idea doc §5.

**`topic_guidance`** — written fresh each turn by stage 1 (§6.3):

```
TOPIC CONTEXT: You just pivoted from [top_9d01] "Data pipeline" to this new topic
(confidence 0.82, related: subtask_of top_9d01). Open your reply with an explicit
statement of the switch (e.g. "Starting a separate topic for schema validation —
it looks like a subtask of the pipeline work."). Make it a statement the user can
correct, never a question that waits for permission. If the user says this was
NOT a new topic, do not argue; the next turn will fold it back.
```

Narration policy (decision Q2): every transition — pivot, return, rollback,
subdivision, and every below-floor downgrade — is narrated as an **explicit
statement**, prominent enough that the user notices the switch; the agent never
asks a blocking in-line question about classification.

### 5.4 Why every topic thread is provider-valid

Provider protocols require tool results to directly follow their assistant tool
call. Both are persisted **as one batch** (`save_messages`, docs/aiix.md §9), and
this design permits topic transitions only:

- at the top of a turn, before anything is saved (stage 1), or
- at a tool boundary, after a complete tool batch is committed (stage-2 tools, §8.3).

Segments therefore always contain whole provider turns. Expansions arrive as
ordinary tool results inside the current turn (§8.2), so they are adjacent by
construction. No repair pass or adjacency scanner is needed — the property is
structural.

---

## 6. Turn workflow

### 6.1 Pipeline

```
request.run.message ──▶ Orchestrator._handle_run_message (unchanged)
                              │
                              ▼
              RuntimeObject(agent) operation: AgentTurnExecutor (unchanged)
                              │
                              ▼
         TopicAgentRuntime.run_message  (the new engine, §7)
         ┌────────────────────────────────────────────────────────┐
         │ 0. status/identity checks, drain-only turns (inherited) │
         │ 1. STAGE 1  classify(new user text)      [1 inference]  │
         │ 2. apply transition via TopicService (under session lock)│
         │    PIVOT/RETURN may add: close-summary   [≤1 inference] │
         │ 3. persist input (joins active topic's open segment)     │
         │ 4. memory capture (inherited)                            │
         │ 5. STAGE 2  model/tool loop (inherited), each iteration: │
         │      compose TopicContextFrame → ACE → gateway           │
         │      tools may expand/close/return (§8)                  │
         │ 6. bookkeeping: decision log, usage log, scores, edges   │
         └────────────────────────────────────────────────────────┘
```

Every stage-1 outcome is appended to `topics.decisions` (bounded ring, default 50):

```jsonc
{"at": "...", "turn_signature": "sig_...", "input_info_id": "info_...",
 "action": "continue|pivot|return|rollback|subdivide", "target": "top_...",
 "related": [{"target": "top_...", "kind": "subtask_of", "strength": 0.8}],
 "confidence": 0.82, "source": "model|heuristic|policy", "downgraded": false}
```

A `subdivide` decision additionally stores its applied partition (child ids,
titles, segment boundaries, `resume_child_id`) so replay can reapply it verbatim
without inference (§11.6).

### 6.2 Stage 1 — `TopicClassifier`

`src/aiix/runtime/topic_classifier.py`, modeled directly on `AgentTriageService`:

- **Inputs:** active topic title/abstract + last N thread messages (default 6,
  truncated), the folded index (same rendering as `topic_index`), and the new user
  message.
- **Call:** `ModelGateway.complete_for_session(session_config=…, messages=[one
  user ModelMessage], tools=[], system_prompt=prompts/internal/topic_router)`. A
  `topic_context.classifier_model` config override is merged into a *copy* of the
  session config so a cheaper model can classify while the session model responds.
  Mock backend (`AIIX_MODEL_BACKEND=mock`) covers it automatically.
- **Output (strict JSON):**

```jsonc
{"action": "continue",                                   // or pivot/return/rollback
 "target_topic_id": null,                                 // return/rollback target
 "new_topic": {"title": "...", "abstract": "..."},        // pivot only
 "related": [{"topic_id": "top_...", "kind": "subtask_of", "strength": 0.8}],
 "salvage": false,                                        // rollback: fold content back?
 "confidence": 0.0}
```

- **Skip conditions (policy, no inference spent):** first message of a new session
  (triage already ran and seeds the first node, §11.1); `role/origin` not
  `user/user` (workflow-driver inputs, subagent reports, system notes are
  continuations of the active topic by definition); fewer than 2 nodes and message
  under a length floor (nothing to return to; treat as continue unless long enough
  to plausibly pivot).
- **Fallbacks:** any gateway failure or unparsable output → `CONTINUE` with
  `source: "heuristic"`. A `pivot`/`return` under `confidence_floor` (default 0.55)
  is **downgraded to CONTINUE** and stage 2 receives a `topic_guidance` note telling
  the model to state the ambiguity explicitly in its reply — a correctable
  statement, not a question that gates the work (decision Q2). Trust-by-default
  with cheap correction, never a blocking confirmation prompt (idea doc §6).
- `return`/`rollback` targets must exist, else downgrade to continue. `rollback` is
  additionally only honored when the target of the objection is a node created by
  one of the last `rollback_horizon` (default 3) decisions (§6.4).

### 6.3 Applying transitions (`TopicService`)

**CONTINUE** — no graph change. Input saves into the active open segment.

**PIVOT** —

1. Close the active node: seal its open segment (`last_info_id` = current tail),
   set `status="folded"`, run the close summary (§6.6) unless one exists and is
   fresh.
2. Create the new node (`origin: "pivot"`, abstract/title from classifier output),
   with one open segment starting at the incoming message.
3. Create/strengthen edges from `related` (explicit-signal increment, §10.2).
4. Set `active_topic_id`, write the decision, emit the stage-2 guidance block.

**RETURN** —

1. Close the current node as in PIVOT steps 1 (this produces "B's results").
2. Set target `status="active"`, open a new segment at the incoming message,
   increment `revisit_count`.
3. Increment the functional signal on the `current → target` edge (B's results are
   about to be consumed by A).
4. The closed node enters the `topic_results` window so stage 2 resumes the target
   *knowing what B produced* without B's history.

**ROLLBACK** (user objected to a recent mis-classification) —

1. Identify the mistaken node (classifier `target_topic_id`, restricted per §6.2).
2. Salvage: append the mistaken node's segments to the correct node's segment list
   (transcript order is preserved automatically because segments are views — D1),
   and mark the correct node's summary `stale`.
3. Delete the mistaken node and its edges; write the decision; activate the correct
   node with an open segment; guidance block tells stage 2 to acknowledge briefly.

No orphaned branches are possible: nodes own only views, and edges die with their
node.

### 6.4 Crash windows in the transition

Steps 1–2 of §6.3 are one `mutate_topic_state` write; the input message save is a
second write. A crash between them leaves a sealed/created node and no incoming
message: hydrate-repair (§11.5) sees an active node whose open segment is empty —
harmless, kept. A crash *before* the topic write loses nothing (turn recovery
already marks the turn interrupted). There is no window in which a message exists
in the transcript without membership, except legacy/linear sessions, which the
safety-net rule also covers.

### 6.5 Mid-turn input

Queued `SESSION_INPUT` instructions drained at safe checkpoints are appended to the
active topic (they extend the open segment via the save hook) and are **not**
classified mid-loop. Rationale: the drain sites sit between inference and commit
where an extra model call would multiply cost and interact badly with the
stale-response discard; and a user interjecting during active work is overwhelmingly
continuing it. If the interjection was actually a pivot, the next turn's classifier
sees it at the top of the tail and pivots then — one turn late, never lost. The
drain/stale-discard/yield logic in `AgentRuntime.run_message` is inherited untouched.

### 6.6 Close summaries

Producing the three-part summary when a node folds:

- **Stage-1 closes** call `TopicSummarizer` (`topic_classifier.py` sibling): one
  `complete_for_session` call with `prompts/internal/topic_close`, input = the
  folding topic's thread (truncated tail-first to a token budget), output = strict
  JSON `{goal, approach, results, abstract, completion, candidate_memories[]}`.
  Failure fallback: keep the previous summary marked `stale`, or synthesize a
  minimal abstract from the node title + first user message — folding never blocks
  the turn.
- **Stage-2 `topic_close` tool calls** (§8.3) accept an **agent-authored** summary
  in the tool arguments — the responding model already has the topic in context, so
  this costs zero extra inferences and is usually higher quality.
- Re-folding a revisited node re-runs summarization only if `stale` or if new
  segments were added; `revision` increments each rewrite. This is the designed
  answer to the idea doc's "summary freshness" open question: versioned, refreshed
  at fold time, never mid-topic.

Worst-case turn cost is 3 inferences (classify + close + respond) on a
pivot/return, 1 on a continue, plus 1 more on the rare turn that triggers
subdivision (§6.7). Per decision Q1 all internal inferences stay on the session
model; the `classifier_model`/`summarizer_model` overrides remain as an escape
hatch, not a recommendation. Per decision Q3 summarization stays synchronous;
the stub-fold/deferred path is the designated revisit if pivot latency proves
annoying (§15).

### 6.7 Oversize subdivision (re-classification)

Decisions Q4/Q5: a topic whose thread has outgrown its budget is never truncated
and never silently compacted — it is **subdivided**: a re-classification pass
regroups it into a structural **parent topic node with smaller subtopic
children**, and full-thread restoration then applies to the child that continues
the work.

**Triggers** (both are a cheap size check,
`thread_chars(node) > subdivide_threshold_chars`):

1. **Turn start** — before stage 1, if the ACTIVE node is oversized, subdivide it
   and keep the tail child active; classification then proceeds normally against
   that child.
2. **RETURN resolution** — if a RETURN target is oversized, subdivide it before
   unfolding and land the RETURN on the child the subdivision names as the
   natural continuation.

**Mechanism** — one `complete_for_session` call with
`prompts/internal/topic_subdivide`:

- Input: an elided rendering of the oversized thread — user messages in full,
  assistant text truncated, tool results dropped — every item anchored by its
  `info_id`, bounded by `subdivide_input_budget_chars`. The prompt states that
  boundaries may only fall between whole persisted turns.
- Output (strict JSON): 2–`subdivide_max_children` children, each
  `{title, abstract, first_info_id, last_info_id}`, covering the parent's span in
  order; a `resume_child_id` naming the child that continues the live work; and a
  refreshed parent abstract.
- Failure fallback (T4): keep the node as-is and proceed — an oversized thread is
  degraded behavior, not an error; the trigger simply fires again next turn.

**Graph transformation** (one `mutate_topic_state` write, then a `subdivide`
decision entry recording the full partition):

1. The parent's segments are re-sliced onto the children — pure membership
   reassignment (D1) at whole-turn boundaries (T3); no message moves.
2. Children are created with `origin: "subdivide"`, a `subtask_of` edge to the
   parent at strength 1.0 (structural — exempt from decay, §10.2), and summaries
   marked `stale`, with the subdivision-produced abstracts standing in until each
   child's next fold.
3. The parent keeps its id, summary, score history, and outward edges; drops to
   zero segments; and folds. It stays in the index as the umbrella entry, and
   `topic_expand` on it returns its summary plus its children's index lines
   instead of a giant thread.
4. If the parent was ACTIVE, the tail child becomes ACTIVE with the open segment;
   on a RETURN, `resume_child_id` is activated instead. Stage 2 receives a
   `topic_guidance` note so the split is narrated explicitly (decision Q2).

Subdivision is synchronous like every transition (decision Q3) and rare by
construction: it fires once per threshold crossing, and the children it produces
sit far below the threshold. Recursion needs no special rule — a child that later
outgrows the threshold is just another oversized node, and its own subdivision
hangs its children under *it* by the same edges.

---

## 7. The new runtime type: `TopicAgentRuntime`

### 7.1 Positioning (D5)

```
RuntimeObject (kind="agent", session host, unchanged wrapper)
  └── AgentRuntimeModule (unchanged: SESSION_INPUT / UPDATE port contract)
        └── engine: AgentRuntime            ← linear sessions (today's behavior)
                    TopicAgentRuntime       ← sessions with context_mode="topic"
```

- New class in `src/aiix/runtime/topic_agent.py`:
  `class TopicAgentRuntime(AgentRuntime)`. It is a *runtime engine type*, selected
  per session; the runtime **kind** stays `agent`, so:
  - `SESSION_HOST_RUNTIME_KINDS`, `RuntimeRegistry`, `RuntimeScheduler`,
    `RuntimeRouter`, ports, and every `_session_runtime(session_id, "agent")`
    lookup in the orchestrator are untouched;
  - recovery keeps recreating "stable agent hosts as fresh idle wrappers" with no
    new rules;
  - `AgentTurnExecutor`, drain-only turns, instruction lifecycle, and yield
    semantics apply verbatim.
- Composition: engines are already minted per session host —
  `Orchestrator._ensure_session_runtimes` calls
  `ApplicationContext.main_agent_runtime_factory()` when it wraps the session's
  `AgentRuntimeModule`. The factory signature widens from `Callable[[], AgentRuntime]`
  to `Callable[[SessionRecord], AgentRuntime]` (the call site holds the session
  already), and `bootstrap.build_main_agent_runtime` becomes the selector:

```python
def build_main_agent_runtime(session: SessionRecord) -> AgentRuntime:
    if session_mode(session) == "topic":
        return TopicAgentRuntime(..., topic_service=topic_service,
                                 classifier=topic_classifier, composer=topic_composer)
    return AgentRuntime(...)
```

  One call site changes; both engines stay stateless across turns (all state flows
  through `SessionService`). `session_mode` reads the session config key `context_mode`
  (`"linear"` default; `"topic"` opt-in; workspace default via
  `core.agent.topic_context.enabled_default`). The mode is fixed at session
  creation — flipping an existing linear session on is a one-way, explicit
  `/session.config` action that seeds one node covering the whole existing
  transcript (§11.5 rule 3 does this for free).

**Rejected alternative — a new runtime kind (`topic_agent`).** It would duplicate
the session-host cardinality rules, orchestrator lookups, and recovery paths for
zero behavioral gain: everything that differs lives in the engine's turn semantics,
which is exactly the seam `AgentRuntimeModule(engine=…)` already exposes. Adding a
kind is the "parallel route" the repository guide forbids.

**Rejected alternative — a feature module.** Modules cannot filter the message
thread (read-only `ModuleContextRequest`), cannot hook message-save membership, and
cannot bump the session schema. A module could only fake folding by prompt
injection, which does not shrink context — the entire point.

### 7.2 What the subclass overrides

`AgentRuntime.run_message` today performs: input persistence → memory capture →
conversation build → loop. The subclass needs three seams; the base class is
refactored (no behavior change for linear sessions) to expose them as protected
hooks rather than by copying the 400-line loop:

```python
class AgentRuntime:
    def _ingest_input(self, …) -> MessageRecord | None:
        # current save/save_once + memory-capture behavior (extracted as-is)
    def _build_conversation(self, session_id, runtime_id) -> list[CanonicalMessage]:
        # current full-transcript build (already a method)
    def _frame_for_iteration(self, …) -> TopicContextFrame | None:
        return None   # linear engine: no frame; ACE behaves exactly as today

class TopicAgentRuntime(AgentRuntime):
    def _ingest_input(self, …):
        # STAGE 1 for eligible inputs (§6.2), apply transition (§6.3),
        # then super()._ingest_input(…) — the save hook assigns membership
    def _build_conversation(self, …):
        # resolve active-topic segments + uncovered tail (§5.2)
    def _frame_for_iteration(self, …):
        # TopicContextComposer.compose(session_id) — re-read each iteration so
        # mid-turn transitions (§8.3) and rollbacks are picked up naturally
```

`prepare_context` receives `frame=self._frame_for_iteration(…)` inside the loop.
Everything else — tool fan-out, confirmations, deferred signatures, yields,
`_update_conversation_status`, error paths — is inherited.

One additional loop touch in the base class (guarded by a frame marker, inert for
linear sessions): after a tool batch commits, if any `ToolResult.output` carries
`{"topic_transition": {...}}` (§8.3), the engine rebuilds `conversation` from
storage before the next iteration instead of continuing to append to the in-memory
list. This mirrors the existing "stale response discarded after mid-turn input"
philosophy: context is recomputed when reality changed under the loop.

### 7.3 Lifecycle, cancellation, updates

- One operation at a time, cooperative cancellation at the inherited checkpoints;
  stage-1/stage-close inferences sit before the loop and are covered by the same
  cancellation token check that guards the first iteration.
- `UPDATE` packages (subagent results, shell-job completions) drain exactly as
  today and join the active topic. `AgentUpdateType.warrants_inference` semantics
  unchanged.
- Drain-only turns never classify (no new user text) — they extend the active
  topic and obey the existing "don't spend an inference to say nothing" rule.

### 7.4 Background curation (deferred runtime)

Scoring decay, edge pruning, archival, and candidate-memory promotion do **not**
need their own runtime in v1: they run inline at fold time plus one sweep on
session resume (§10.4), both already inside locked session operations. If sweep
cost ever grows, the designed home is a `module.topic.curator`-style persistent
serial runtime following the `WorkflowDriverRuntime` precedent (`max_operations=1`,
retire-on-idle `on_result` hook) — but as a core runtime registered by the
orchestrator, not a module. This is explicitly Phase 4+ (§14) and changes no
contract designed here.

---

## 8. Tools

### 8.1 Definitions

Registered in bootstrap alongside the core tools; `tool_group: "local"` (visible to
main-agent areas), `runtime_kind: "shell_execution"` (the shared tool host —
execution is a fast metadata operation, `concurrency_class: "parallel"`),
`direct_callable: True` so `/core.tool_call.topic_*` works for inspection,
`requires_confirmation: False` (all effects are internal and reversible).
Handlers close over `TopicService` and read `session_id` from
`ToolExecutionContext`, exactly like other core coordination tools.

| Tool | Arguments | Effect |
| --- | --- | --- |
| `topic_expand` | `topic_id`, `reason` | Read-only. Returns the folded node's summary **and** its rendered thread (tail-first, budget-capped) as the tool result. Logs `usage_log` entry with `trigger=reason`; bumps `expansion_count`. |
| `topic_close` | `summary {goal, approach, results}`, `completion`, optional `exclusion_note`, optional `candidate_memories[]` | Stage-2 fold of the active topic with an agent-authored summary (§6.6); opens a fresh empty ACTIVE node (`origin:"pivot"`). Emits `topic_transition` marker. |
| `topic_return` | `topic_id`, optional `summary` | Stage-2 fold of the active topic (agent summary or summarizer), then activates the target as §6.3 RETURN. Emits `topic_transition` marker. |

Stage 1 needs no tools — it is a single structured-output inference (`triage`
precedent), which is cheaper and more reliable than tool-call plumbing for a
three-way decision, and keeps the mock/replay story simple.

### 8.2 `topic_expand` and "injected before the response is finalized"

The idea doc injects expansions into the prompt; mechanically, a tool result *is*
the injection — it lands in the thread adjacent to its call, provider-valid by
construction, visible to the very next iteration. Deviation to note: the expansion
becomes part of the active topic's history. That is acceptable and self-limiting —
when this topic later folds, the summarizer reads it as source material and the
raw expansion is folded away with everything else. `origin: "tool"` and
`name: "topic_expand"` make expansions identifiable for the use-attribution pass
(§10.3) and for any future compaction.

### 8.3 Mid-turn transitions

`topic_close`/`topic_return` execute at a tool boundary: the assistant tool-call +
result batch is committed to the *old* topic's final segment first
(`save_messages`), then the handler's graph mutation runs, then the engine sees the
`topic_transition` marker and rebuilds context (§7.2). The next inference therefore
sees: the target/new topic's thread, the just-folded topic in `topic_results`, and
no dangling tool call (the pair lives, complete, in the folded segment). The turn's
originating user message stays in the folded topic — stage-1 RETURN is the path
that attributes "let's go back to X" messages to X; stage-2 returns are for
agent-initiated refocusing mid-work, where that attribution question doesn't arise.

---

## 9. Prompts

New assets under `src/aiix/config/prompts/internal/` (same conventions as
`triage_router.md`: strict JSON, no prose outside it):

- `topic_router.md` — stage-1 contract of §6.2: the three actions plus rollback,
  the relatedness output, calibration guidance ("prefer continue when in doubt";
  "an aside or a question *about* the active work is not a pivot"; "an explicit
  'back to …' is a return").
- `topic_close.md` — the three-part summary contract of §6.6, including abstract,
  completion judgment, exclusion-note guidance for rejected directions, and
  candidate-memory extraction rules ("durable user preferences/behaviors only;
  mark, don't decide").
- `topic_subdivide.md` — the §6.7 partition contract: child boundaries at
  whole-turn `info_id` anchors, per-child title/abstract, `resume_child_id`, and
  a refreshed parent abstract.

Frame-block headers (`topic_index` / `topic_results` / `topic_guidance` templates)
live in `topic_context.py` beside the composer rather than as prompt assets — they
are structured renderings of data, like the workflow module's `render_context`, not
free-form behavioral prompts. `behaviors/main_agent.md` gains a short section on
narrating transitions and honoring user corrections.

---

## 10. Scoring, edges, curation

### 10.1 Honest signal inventory

The idea doc's table, filtered by what this codebase can measure today:

| Signal | v1 source | Default weight |
| --- | --- | --- |
| Explicit statements | Classifier `related[]` output; `topic_return`/`topic_expand` with a stated `reason` | 0.5 |
| Functional dependency | RETURN transitions (B's results consumed by A); expansions followed by use (§10.3) | 0.3 |
| Lexical similarity | Token-overlap between node abstracts (stdlib only) | 0.2 |
| Temporal proximity | Adjacent decisions in the log | 0.0 (logged, unweighted) |

Weights live in config (§12) and feed `strength = clamp(Σ wᵢ · norm(signalᵢ))`,
recomputed whenever a counter changes. Embeddings become a drop-in third signal
behind a `SimilarityProvider` protocol when an embedding adapter ever exists —
nothing else changes.

### 10.2 Edge updates

- Classifier `related[]` → increment `explicit` on `(new/current → target, kind)`.
- RETURN → increment `functional` on `(closed → activated)`.
- `topic_expand` whose expansion is judged used (§10.3) → increment `functional`
  on `(active → expanded)`.
- Curation sweep decays counters multiplicatively (`edge_decay`, default 0.95 per
  sweep) and drops edges under `edge_min_strength` (default 0.1). Structural
  `subtask_of` edges created by subdivision (§6.7) are exempt from decay and are
  never dropped while both endpoints exist.

### 10.3 Node reference score and use-attribution

`weighted_reference_score += 1.0` per meaningful RETURN, `0.6` per used expansion,
`0.2` per unused expansion, `0.1` per classifier mention that created/strengthened
an edge; multiplicative decay per sweep. "Used" is filled in at turn end by a
zero-inference heuristic: the expansion's `used` flag is set when the final
assistant text or any subsequent tool argument in the same turn references the
expanded topic's title tokens or id. This is deliberately crude and labeled as such
in the record (`used: true|false|null`); the log keeps the raw trigger so a better
attributor (or an eval) can rescore later. Name-drops therefore score near zero and
decisions-driving retrievals accumulate — which is all the compression policy needs.

### 10.4 Pruning and archival

Curation sweep (fold-time + session-resume, §7.4) applies, in order:

1. decay scores and edge signals;
2. nodes with `status="folded"`, `completion="done"`, score `< prune_min_score`,
   age `> prune_min_age_hours`, and no edge stronger than `prune_min_edge` →
   `status="archived"`; if an `exclusion_note` exists it becomes the node's entire
   index presence (the "+N archived" line);
3. never archive below `keep_min_topics` non-archived nodes, never the active node,
   never a node inside the current `topic_results` window;
4. a subdivision parent (§6.7) is archived only after every one of its children
   is archived.

Archived nodes keep segments and summaries in `session.json` (messages were never
going to be deleted anyway — D1) and remain expandable by explicit id; they merely
vanish from the index. True deletion stays out of scope: retention continues to
govern only runtime records and temp artifacts, untouched.

---

## 11. Integration with existing subsystems

### 11.1 First-turn triage

Unchanged and complementary: `AgentTriageService` still names the session and picks
the area. In topic mode, `apply_triage_result` additionally seeds node #1
(`origin: "triage"`, title/abstract from the decision) covering the transcript from
its beginning. The stage-1 skip rule (§6.2) prevents double inference on turn one.

### 11.2 Memory

`capture_session_memory_from_user_message` continues untouched (it is orthogonal,
message-level). Topic folding adds the *deliberate* channel: summarizer-extracted
`candidate_memories` sit on the node until a promotion step (user command or a
future curator pass) validates them into `SimpleMemoryService` — matching both the
idea doc ("validated before promotion, rather than auto-committed") and the
existing scaffold flags (`enable_user_profile_memory`, `enable_long_term_memory`).

### 11.3 Subagents and the workflow module

- `start_subagent` flow byte-identical; the acknowledgement, yield, and final
  `BackgroundResult` all land in whatever topic is active when they drain. A
  delegation is *not* auto-modeled as a topic: the subagent already has isolation
  and a compact fold of its own.
- Workflow-driver `SESSION_INPUT`s (`origin="workflow"`) skip classification
  (§6.2) and continue the active topic. A session that runs a durable workflow is
  in practice single-topic while the driver owns it; the two graphs (workflow DAG =
  *plan*, topic graph = *conversation history*) stay independent, as they describe
  different things.

### 11.4 Frontends

v1 surfaces transitions purely through stage-2 narration — no protocol change on
the hot path. v2 (optional, cleanly additive): a typed
`signal.topic.updated` snapshot package following the `signal.task_flow.updated`
precedent for a TUI topic breadcrumb, plus `/topic.list` and `/topic.show <id>`
interface commands over the direct-tool path (`topic_expand` is already
`direct_callable`).

### 11.5 Recovery and hydrate-repair

`TopicService.repair_on_hydrate(session)` runs where `_hydrate_session` already
rebuilds derived state, applying exactly three idempotent rules:

1. no active node (crash mid-transition) → reactivate the most recently updated
   folded node with a fresh open segment (`origin: "recovery"` decision logged);
2. active node's open segment empty → keep (harmless, §6.4);
3. main-transcript messages not covered by any segment (legacy session flipped to
   topic mode, or pre-hook writes) → append to the active node's open segment and
   mark its summary stale.

Startup runtime recovery, lost-runtime records, job reattachment: all unchanged —
topics are session data, not runtime state, and the wrapper kind didn't change.

### 11.6 Replay and the mock gateway

Classifier and summarizer calls route through `complete_for_session`, so the mock
backend already intercepts them — but scripting them per-turn would make every
topic-mode replay case brittle. Instead, D6 pays off: `ReplayRunner` composes the
topic engine with a `ScriptedTopicClassifier` that replays `topics.decisions`
records (matched by input `info_id`; `subdivide` entries reapply their stored
partition, §6.7) instead of calling the gateway, and a pass-through summarizer
that replays stored summaries by `(topic_id, revision)`.
Replay stays deterministic, zero extra actor queues, and the recorded session's
transitions reproduce exactly. `ReplayProducer` copies the `topics` section into
the case file. Linear-mode replays are unaffected.

---

## 12. Configuration

Workspace (`core.agent.topic_context`, all defaults shown):

```jsonc
{
  "enabled_default": false,
  "classifier_model": null,          // null = session model (decision Q1: this
  "summarizer_model": null,          // default is the decision, not a placeholder)
  "confidence_floor": 0.55,
  "rollback_horizon": 3,
  "index_max_entries": 24,
  "abstract_max_chars": 240,
  "topic_summary_budget": 2400,
  "classifier_tail_messages": 6,
  "results_window_turns": 6,
  "subdivide_threshold_chars": 120000,
  "subdivide_input_budget_chars": 60000,
  "subdivide_max_children": 6,
  "edge_weights": {"explicit": 0.5, "functional": 0.3, "lexical": 0.2},
  "edge_decay": 0.95, "edge_min_strength": 0.1,
  "score_decay": 0.97,
  "prune": {"min_score": 0.2, "min_age_hours": 72,
             "min_edge": 0.25, "keep_min_topics": 8},
  "log_limits": {"decisions": 50, "usage_per_node": 20}
}
```

Session config: `context_mode: "linear" | "topic"` (persisted with the other safe
behavioral keys; sticky per session per §7.1).

---

## 13. Invariants — preserved and added

Preserved verbatim (worth stating because they constrain every section above):

- Orchestrator remains the only routing/runtime-creation authority; no new
  `PortDataType` on the hot path; `AgentRuntimeModule`'s port contract unchanged.
- Tool execution stays inverted through definition-selected shared runtimes; the
  model still cannot choose a runtime route.
- One self-contained `session.json` per session; every topic mutation under the
  `SessionService` lock; hard schema cutover (v11), no compatibility readers.
- Messages are append-only with unique info ids; provider tool turns persist as one
  batch; canonical context stays provider-neutral; ACE stays the single
  prompt-producing boundary.
- A runtime status describes executor lifecycle; work outcome travels in responses.
- Mid-turn input still discards stale model responses; yields, drain-only turns,
  and cancellation checkpoints unchanged.

New invariants introduced by this design:

- **T1** Exactly one ACTIVE topic per topic-mode session; only its final segment is
  open.
- **T2** Segments are ordered, non-overlapping views; a message's membership can
  change (rollback salvage) but the message itself is immutable.
- **T3** Topic transitions occur only at turn tops or committed tool boundaries;
  therefore every topic thread is a valid provider conversation.
- **T4** Classification/summarization failures degrade to CONTINUE / stale-summary;
  the topic layer may never fail a turn that plain `AgentRuntime` would complete.
- **T5** Every transition is recorded in the decision log before the turn ends.
- **T6** Folding is lossless: nothing but index visibility is ever removed
  (archival included).
- **T7** Subdivision re-slices membership only at whole-turn boundaries and never
  alters a message; T2 and T3 hold across it, and the parent's identity, summary,
  and edges survive it.

---

## 14. Phased implementation plan

Each phase is a hard cutover of its own surface, lands with executable scripts
(repo convention), and leaves linear sessions bit-identical throughout.

**Phase 1 — Frame at rest.** `models.py` schema v11 + validation; `TopicState`
records; `SessionService` topic primitives + save-hook membership;
`TopicService` (transitions, rollback, repair-on-hydrate); no engine changes.
`scripts/test_topic_state.py` (schema, segments, transitions, rollback, crash-window
repairs).

**Phase 2 — Frame in flight + the runtime.** `TopicContextComposer`; ACE `frame`
parameter; `AgentRuntime` hook extraction (`_ingest_input`, `_frame_for_iteration`);
`TopicAgentRuntime`; `TopicClassifier`/`TopicSummarizer` + `internal/` prompts;
engine selection by `context_mode`; triage seeding. `scripts/test_topic_runtime.py`
with the mock gateway scripting classifier JSON (continue/pivot/return/downgrade/
fallback) and asserting assembled canonical contexts (thread filtering, block order,
budgets).

**Phase 3 — Tools, bookkeeping, subdivision.** `topic_expand/close/return` +
mid-turn rebuild marker; oversize subdivision (§6.7) with its
`internal/topic_subdivide` prompt; decision/usage logs; scores and edges;
use-attribution; `topic_guidance` narration flow. `scripts/test_topic_tools.py`;
`scripts/test_topic_subdivide.py` (threshold triggers at turn start and RETURN,
partition application, parent umbrella behavior, recursive case, replayed
partitions); plus a `test_topic_rollback.py` covering the worked example from the
idea doc end-to-end (A → pivot B → return A with B's results → user correction
path).

**Phase 4 — Curation + surfaces.** Sweep (decay/prune/archive), candidate-memory
promotion command, replay support (`ScriptedTopicClassifier`, producer copying
`topics`), optional `signal.topic.updated` + `/topic.*` commands, docs
(`docs/aiix.md` §5/§9/§10 updates + this file graduating into `docs/`).

Suggested first validation loop before Phase 3: run Phase-2 behind
`context_mode="topic"` with real providers on a handful of long mixed-topic
sessions and read the decision log — classification accuracy (idea doc open
question #1) is measurable from `decisions[]` + user-correction rate alone, before
any scoring work lands.

---

## 15. Decision record (all questions answered 2026-09-01)

The six open questions from the first draft were answered by the project owner.
Their content is folded into the body; this section records the answers for
traceability.

- **Q1 — Internal-inference model: stay on the session model.**
  `classifier_model`/`summarizer_model` default to `null`, and that default is the
  decision, not a placeholder awaiting data. The overrides remain purely as an
  escape hatch (§6.6, §12).
- **Q2 — Narrate explicitly, never ask.** Every transition — pivot, return,
  rollback, subdivision — and every below-floor downgrade is narrated as an
  explicit, noticeable statement in the reply; the agent never asks a blocking
  in-line question about classification. Floor confirmed at 0.55 (§5.3, §6.2).
- **Q3 — Summarization stays synchronous for now.** Accepted for v1, including
  the subdivision inference. The stub-fold + deferred-curator path (§7.4) is the
  designated revisit if pivot latency proves annoying in real use; the schema
  already supports it (`summary.stale`, `revision`).
- **Q4 — RETURN always restores the full thread; huge threads are subdivided
  first.** No truncation cap. If the target thread is oversized, a
  re-classification pass divides it into smaller subtopics (§6.7) and the RETURN
  lands on the continuing child, whose full thread is restored.
- **Q5 — Single-topic overflow is in scope, solved by the same mechanism.** An
  ACTIVE topic crossing the size threshold is regrouped into a main topic node
  with subtopic children (§6.7). In-topic truncation/compaction is off the table;
  D9 makes this a first-class rule.
- **Q6 — Scores accumulate from the crude heuristic now.**
  `weighted_reference_score` builds from the §10.3 lexical heuristic starting in
  Phase 3, with records labeled by attribution source so a model-based attributor
  can rescore later without schema changes.
