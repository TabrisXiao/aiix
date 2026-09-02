# The topic agent runtime — design

This document designs the **runtime** that hosts the topic-based context workflow:
the second session-host kind that `topic-context-implementation.md` names
`topic_agent`. That document owns the data model (turns, nodes, edges), the
classifier contract, tools, scoring, and configuration. This one owns everything
between the orchestrator and the model call: how the runtime kind is composed,
woken, and recovered; how one topic turn executes end to end; and how the context
frame is assembled for every inference.

Where the two documents overlap, this one is the runtime authority. §11 lists every
place this design deliberately deviates from `topic-context-implementation.md` and
why — each deviation comes from a fact in the current source that the implementation
doc did not account for.

Everything cited below was verified against the working tree at the time of writing.
Nothing here has been implemented.

---

## 1. How a session host runs today

The design extends this machinery; none of it is replaced.

| Fact | Source |
| --- | --- |
| A session host is one `RuntimeObject` wrapping an `AgentRuntimeModule`, which pairs an engine (`AgentRuntime`) with a turn executor callable | `runtime_modules.py:45`, created only at `orchestrator.py:2060` |
| The module's public inbox contract is `PortDataType = {SESSION_INPUT, UPDATE}` | `runtime_modules.py:48` |
| Senders name that enum **by class**: `AgentRuntimeModule.PortDataType.SESSION_INPUT` at `orchestrator.py:2581` and `:1517`, `...UPDATE` at `orchestrator.py:2402` and `shell_execution.py:631` | grep-verified, four sites |
| The engine's inbox drain accepts an instruction iff `isinstance(data_type, AgentRuntimeModule.PortDataType)` | `agent.py:461` |
| A turn is one `AgentTurnPayload`; `content=None` marks a drain-only wake turn with `origin="runtime"` | `runtime_modules.py:22`, built at `orchestrator.py:2349` |
| `AgentTurnExecutor.__call__` brackets the engine call with `begin_turn_recovery` / `finish_turn_recovery`, runs first-message triage for `origin == "user"`, emits the close, and retires the inbox | `agent_turn.py:184`–`326` |
| The engine saves the user message **before** building the conversation, then builds it from `session_service.list_messages` | `agent.py:376`–`393`, `:409`, `_build_conversation` at `:969` |
| Every later persisted message is appended to the same agent list inside `_save_messages_locked` under one session lock | `session_service.py:844`, append at `:915` |
| The engine re-runs `prepare_context` every loop iteration, so instruction blocks are recomputed per inference | `agent.py:582` |
| The environment heads-up is persisted at **session creation**, before any turn exists | `session_service.py:139` → `:922` |
| Every caller of `_session_runtime` passes the literal `"agent"` | 7 call sites: `orchestrator.py:421, 1007, 1850, 2393, 2460, 2478, 2565` |
| `_submit_background_result` branches on the literal runtime kind `"agent"` to pick the UPDATE data type | `orchestrator.py:2401` |
| Engine factories are context-owned closures; the orchestrator only selects one | `bootstrap.py:466` (`build_main_agent_runtime`), field at `:80` |
| Session history on resume is served inline by `_handle_session_resume` (there is no `_handle_session_history`) | `orchestrator.py:1760`, messages at `:1815`–`:1825` |
| `SessionRecord.from_dict` validates info-id uniqueness by walking `agent.messages` directly | `domain/models.py:389`–`401` |

---

## 2. Design overview

```text
frontend RUN_MESSAGE ──> _handle_run_message ──> session host RuntimeObject
                                                   kind = session.host_kind
                                                   module = AgentRuntimeModule   (shared class, §4)
                                                     engine  = AgentRuntime + TopicContextStrategy
                                                     execute = TopicAgentTurnExecutor

TopicAgentTurnExecutor.__call__            (§5)
  begin_turn_recovery
  initial triage                            unchanged, user-origin first message only
  classify(user message)                    bounded model call, never raises
  TopicService.apply_assignment             fold / open node / rollback, open TurnRecord
  engine.run_message(...)                   the existing loop, untouched signature
    save user msg  ──────────────┐
    strategy.build_conversation  │  all writes land in the open turn (§6.4)
    loop: prepare_context        │    + topic index block, + transition block (§6.2)
          model / tools / saves ─┘
  finally: TopicService.close_turn, finish_turn_recovery, retire inbox
```

Two principles carry the whole design:

- **The engine does not know topics exist.** `AgentRuntime` gains one injected
  collaborator (`ContextStrategy`) and zero topic-specific branches. Everything
  topic-shaped lives in the executor, the strategy, and `TopicService`.
- **All topic state is persisted state.** The strategy and the save path resolve
  "the open turn" and "the active topic" from the session record on every call,
  never from in-memory fields. That is what makes a crashed turn recoverable and a
  drain-only wake turn correct with no special bookkeeping (§5.4, §8).

---

## 3. The runtime kind

```python
SESSION_HOST_RUNTIME_KINDS = frozenset({"agent", "topic_agent"})   # domain/models.py:19
```

`SessionRecord.host_kind: str = "agent"`, set at `SESSION_CREATE`
(`session_service.create_session` gains a `host_kind` parameter, `session_service.py:96`)
and immutable for the session's life. `RuntimeRecord.__post_init__` accepts the new
kind automatically because `RUNTIME_KINDS` is derived from the host set
(`domain/models.py:36`). `SESSION_SCOPED_RUNTIME_KINDS` gains the kind too
(`domain/models.py:23`) so registry session-scoping rules keep holding.

The kind string is the durable, self-describing switch: a runtime record on disk
says what workflow its session runs, recovery re-creates the right host without
opening the session config, and the two workflows can never mix inside one session.

---

## 4. Runtime composition

### 4.1 One module class, two kinds — no `TopicAgentRuntimeModule`

The implementation doc calls for a new module class. The source says otherwise, and
this is the first deviation (§11.1):

- `AgentRuntimeModule` is nothing but a pairing of an engine and an executor
  callable (`runtime_modules.py:54`–`71`). A second class would differ only in name.
- The inbox contract must be **literally the same enum object**, not a same-shaped
  copy: senders build packages with `AgentRuntimeModule.PortDataType.SESSION_INPUT`
  / `.UPDATE` (`orchestrator.py:2581`, `:2402`, `shell_execution.py:631`) without
  knowing the target session's kind, and the engine's drain check is
  `isinstance(data_type, AgentRuntimeModule.PortDataType)` (`agent.py:461`). A
  parallel enum would force every sender to resolve the session's host kind first —
  exactly the coupling the implementation doc's §3 promises to avoid — or fail the
  `isinstance` at the engine.

So: **both kinds share `AgentRuntimeModule` and its `PortDataType`.** What differs
per kind is what is injected into it — the engine factory and the executor — and
the kind string handed to `runtime_registry.create`. The module class is the
session-host *shell*; the kind is the session-host *behaviour*. This also keeps
`_submit_background_result` nearly unchanged: the branch at `orchestrator.py:2401`
becomes `if snapshot.runtime_kind in SESSION_HOST_RUNTIME_KINDS`, a change the
implementation doc's file list missed.

### 4.2 Selection: `ApplicationContext.build_session_host_module`

Selection logic belongs in the context, not the orchestrator — the same reasoning
that moved turn execution out of the orchestrator (`agent_turn.py:1`–`12`: whoever
can build a context must be able to build session hosts, so startup recovery can
rehydrate them one day). The context gains one method:

```python
def build_session_host_module(self, host_kind: str) -> AgentRuntimeModule:
    """Pair the engine and turn executor for one session-host kind."""

    if host_kind == "agent":
        return AgentRuntimeModule(
            self.main_agent_runtime_factory(),
            self.agent_turn_executor,
        )
    if host_kind == "topic_agent":
        return AgentRuntimeModule(
            self.topic_agent_runtime_factory(),
            self.topic_agent_turn_executor,
        )
    raise ValueError(f"Unsupported session host kind: {host_kind}")
```

Orchestrator changes, all mechanical:

- `_ensure_session_runtimes` (`orchestrator.py:2047`) passes
  `runtime_kind=session.host_kind` and
  `module=self._ctx.build_session_host_module(session.host_kind)` instead of the
  hardcoded pair at `:2056`–`:2063`.
- `_session_runtime(session_id, kind)` (`orchestrator.py:2249`) **drops the `kind`
  parameter**. All seven callers pass the literal `"agent"` and every one of them
  means "this session's host, whatever it is". The guard at `:2256` disappears; a
  session has exactly one host and asking for it needs no name. This is smaller and
  safer than the implementation doc's "resolve the session's host kind and compare"
  — there is nothing to compare against once the argument is gone.
- `_find_runtime_by_kind` (`orchestrator.py:963`): the branch at `:1005` already
  tests `runtime_kind in SESSION_HOST_RUNTIME_KINDS`; its body just calls the
  now-parameterless `_session_runtime(session_id)`. A module or tool asking for
  either host kind gets the session's own host — asking means "my session's agent".
- `_submit_background_result` (`orchestrator.py:2401`): kind literal → set
  membership, per §4.1.

`_handle_run_message` (`orchestrator.py:2507`) is untouched: it resolves the host
via `_ensure_session_runtimes` + `_session_runtime` and sends `SESSION_INPUT`
either way, which is the payoff of §4.1.

### 4.3 Bootstrap wiring

In `build_application` (`bootstrap.py`), beside the existing main-agent block
(`:466`–`:510`):

```python
topic_service     = TopicService(session_service)
topic_classifier  = AgentTopicClassifier(
    model_gateway=resolved_model_gateway,
    prompt_collection=prompt_collection,
    config=topic_context_config,            # core.topic_context
)
flat_strategy     = FlatContextStrategy(session_service)
topic_strategy    = TopicContextStrategy(topic_service, topic_context_config)

def build_topic_agent_runtime() -> AgentRuntime:
    return AgentRuntime(
        session_service=session_service,
        model_gateway=resolved_model_gateway,
        tool_registry=main_tool_registry,        # + topic tools, below
        context_engineer=AgenticContextEngineer(
            prompt_collection=prompt_collection,
            area_registry=area_registry,
            memory_service=memory_service,
            module_manager=module_manager,
            context_strategy=topic_strategy,     # §6.2
        ),
        memory_service=memory_service,
        tool_call_policy=shell_policy,
        tool_gateway=tool_gateway,
        area_registry=area_registry,
        context_strategy=topic_strategy,         # §6.3
    )

topic_agent_turn_executor = TopicAgentTurnExecutor(
    ...same arguments as AgentTurnExecutor (bootstrap.py:501)...,
    topic_service=topic_service,
    topic_classifier=topic_classifier,
)
```

- `build_main_agent_runtime` gains `context_strategy=flat_strategy` and is otherwise
  byte-identical; with `FlatContextStrategy` the engine behaves exactly as today
  (§6.3).
- The topic tools (`topic_expand`, later `topic_note`) are registered in
  `main_tool_registry` and `exec_tool_registry` next to the delegate tool
  (`bootstrap.py:452`–`:458`), and **not** in `subagent_tool_registry`. The flat
  main agent sees them too but they no-op with a clear error for a session without
  a topic graph; area tool-groups can hide them from flat areas later. Subagents
  (`bootstrap.py:419`) keep `FlatContextStrategy` unconditionally — their engine
  factory is untouched, so topic context structurally cannot leak into delegated
  work.
- `ApplicationContext` gains four fields: `topic_service`,
  `topic_agent_runtime_factory`, `topic_agent_turn_executor`, and the
  `build_session_host_module` method. Like `agent_turn_executor`
  (`bootstrap.py:491`), the topic executor is `None` when no `event_publisher`
  exists.

---

## 5. The turn workflow — `TopicAgentTurnExecutor`

**new** `src/aiix/orchestration/topic_agent_turn.py`.

### 5.1 The shared scaffold

`AgentTurnExecutor.__call__` (`agent_turn.py:184`–`270`) is nine steps; seven are
workflow-independent. Lift them into a base class in `agent_turn.py` and make the
turn body a template method:

```python
class SessionTurnScaffold:                    # today's AgentTurnExecutor, renamed guts
    # unchanged: _reply, _reject, emit_instruction_applied/rejected,
    # _run_initial_triage, _emit_close, _retire_inbox

    def __call__(self, agent_engine, runtime_context, payload) -> None:
        ...begin_turn_recovery, triage gate...          # agent_turn.py:208-217
        result = self._run_turn(agent_engine, runtime_context, payload, sink)
        ...status mapping, _emit_close...               # agent_turn.py:237-252
        ...except/finally exactly as today...           # agent_turn.py:253-270

    def _run_turn(self, agent_engine, runtime_context, payload, sink):
        """One hook. The flat executor calls run_message directly."""
```

`AgentTurnExecutor(SessionTurnScaffold)` overrides `_run_turn` with today's
`run_message` call verbatim (`agent_turn.py:219`–`235`). Recovery bracketing, error
mapping, interrupted/yielded close modes, inbox retirement, and `after_yield`
callbacks are inherited — one implementation, both kinds.

### 5.2 The topic turn

```python
class TopicAgentTurnExecutor(SessionTurnScaffold):
    def _run_turn(self, agent_engine, runtime_context, payload, sink):
        if payload.origin == "user" and payload.content:
            assignment = self._classifier.classify(          # never raises, §6 of the
                session_id=payload.session_id,               # implementation doc
                user_message=payload.content,
            )
            overhead = self._topics.apply_assignment(        # fold + open node + open
                session_id=payload.session_id,               # TurnRecord, one locked
                runtime_id=runtime_context.runtime_id,       # session write
                assignment=assignment,
                turn_signature=runtime_context.key.signature,
            )
            self._topics.record_overhead(payload.session_id, overhead)   # §10
        try:
            return agent_engine.run_message(...)             # identical call to the
        finally:                                             # flat executor's
            self._topics.close_open_turn(
                session_id=payload.session_id,
                runtime_id=runtime_context.runtime_id,
                turn_signature=runtime_context.key.signature,
            )
```

Ordering decisions, each pinned to a code fact:

- **Classification runs inside the recovery bracket** (`begin_turn_recovery` is in
  the base `__call__`, before `_run_turn`). A crash mid-classification is recovered
  exactly like a crash mid-inference: the retried turn re-enters `_run_turn`, and
  `apply_assignment` is idempotent on `turn_signature` — an existing `TurnRecord`
  with that signature is reused and the classifier is **not** re-invoked
  (`_recover_active_turns`, `session_service.py:1074`, replays the turn with the
  same signature).
- **Classification runs after triage.** The first user message of a session opens
  topic 1 from the triage title with no classifier call (implementation doc §6);
  `apply_assignment` sees an empty graph and short-circuits.
- **The turn opens before `run_message`** so the engine's very first save — the
  user message at `agent.py:376`–`393` — already has an open turn to land in.
- **`close_open_turn` is in `finally`**, mirroring where the base clears recovery
  state. It marks the `TurnRecord` closed, stamps the run status
  (completed/yielded/interrupted/failed), and clears the announce flag only on
  completed/yielded — an interrupted turn keeps `announce_pending` set so the
  transition is re-narrated next turn (implementation doc §9). A yielded turn is
  closed like any other: the subagent's later report arrives as a *new* input and
  opens its own implicit turn (§5.4).

### 5.3 Turn lifecycle and the open-turn pointer

`TopicGraph` carries `open_turn_id: str | None` beside `active_topic_id` and
`next_sequence`. `apply_assignment` sets it; `close_open_turn` clears it. It is the
single fact the save path needs (§6.4), and because it is persisted inside
`session.json`, every reader — strategy, save path, recovery — resolves it from the
record under the session lock, never from runtime memory (§2's second principle).

### 5.4 Turns nobody classified: the implicit turn

Three input paths reach the engine without passing through classification:

| Path | Source | Today's behaviour |
| --- | --- | --- |
| Drain-only wake turn | `_wake_runtime` → `AgentTurnPayload(content=None, origin="runtime")`, `orchestrator.py:2349` | Turn starts with no message; queued instructions are applied at `agent.py:554` |
| Mid-turn `SESSION_INPUT` | queued at `orchestrator.py:2579`, applied at a safe checkpoint, `agent.py:443` | Saved into the transcript mid-loop |
| Subagent / runtime report | `origin="subagent"` / `"runtime"` via `_handle_run_message` `:2551` or `UPDATE` | Saved like any input |

Rule: **a persisted message lands in the open turn; if no turn is open, the save
path opens an *implicit* turn** — a `TurnRecord` in the active topic with
`assignment = {kind: "continue", source: "implicit", confidence: 1.0}` and the
running turn's signature. Consequences:

- A mid-turn message joins the open turn and therefore its topic — the
  implementation doc's §7.3 property, enforced at the only place writes happen.
- A drain-only turn that applies instructions gets an implicit turn in the active
  topic at first save; a drain-only turn that applies nothing worth saving opens
  nothing (`agent.py:554`–`577` returns before any save). No empty turns.
- A subagent completion arriving after its delegating turn yielded opens an
  implicit turn in the active topic. If the user pivoted between delegation and
  completion, the report is mis-homed — accepted for v1 and recorded as open point
  §14.1, with the fix sketched there (resolve the owning turn by the request
  signature the report answers).

Implicit turns are why the executor never needs a "was there actually a
classifiable message?" branch beyond the one gate in §5.2: everything else is
handled uniformly at the persistence boundary.

### 5.5 The session-creation preamble

`create_session` persists the environment heads-up **before any turn can exist**
(`session_service.py:139`), so under strict turn ownership it has no home — and
parking it in "the first turn" (implementation doc §5.1) would bury it when topic 1
folds, or strand it if topic 1 is rolled away. Instead `TopicGraph` carries
`preamble: list[MessageRecord]`: session-level system context owned by no topic.

- The save path routes a `role="system"` save into `preamble` when the graph has no
  open turn and no active topic — which is exactly the session-creation window.
- `iter_messages()` yields the preamble first, then turns by `sequence`.
- `build_conversation` prepends it to every topic view, satisfying "the heads-up
  belongs to no topic and is always prepended".

---

## 6. The context frame

### 6.1 `ContextStrategy` — stateless, record-resolved

**new** `src/aiix/runtime/context_strategy.py`. The implementation doc's §5 protocol
is kept; its §7 sketch (a strategy constructed per turn around a `TurnRecord`) is
dropped — §11.2 explains the contradiction. Final form:

```python
class ContextStrategy(Protocol):
    def build_conversation(self, session_id: str, runtime_id: str
                           ) -> list[CanonicalMessage]:
        """The model-facing transcript for the next inference."""

    def message_scope(self, session_id: str, runtime_id: str) -> dict[str, object]:
        """Fields stamped onto messages persisted during this turn."""

    def instruction_blocks(self, origin: InferenceOrigin,
                           messages: tuple[CanonicalMessage, ...]
                           ) -> tuple[InstructionBlock, ...]:
        """Context blocks accompanying those messages."""
```

Both implementations are constructed once at composition (§4.3) and hold only
service references. Every call resolves the active topic and open turn from the
persisted record. That single property makes the strategy correct across crash
recovery, drain-only turns, and mid-turn writes without any threading of per-turn
objects through `run_message` — whose signature does not change.

`FlatContextStrategy`: `build_conversation` is today's
`list_messages(...)`-and-convert verbatim (`agent.py:969`–`977`); `message_scope`
returns `{}`; `instruction_blocks` returns `()`. Bit-for-bit today's behaviour.

`TopicContextStrategy`: `build_conversation` = preamble + active node's turns
flattened in list order; `message_scope` = `{"turn_scope": "open"}` — a marker, not
an id, because the open turn is resolved at save time under the lock (§6.4);
`instruction_blocks` = the folded index block and, while the open turn has
`announce_pending`, the transition block (both specified in the implementation
doc §5.1/§9).

### 6.2 Frame assembly per inference

The engine re-runs `prepare_context` each iteration (`agent.py:582`), so the frame
is recomputed per inference from current graph state — cheap string assembly, no
model calls. Final block order in `AgenticContextEngineer.prepare_context`
(`agentic_context_engineering.py:48`), with the one insertion marked:

```text
working_area                agentic_context_engineering.py:81
behavior_guide              :86
user_system_prompt          :94        (when set)
fallback_system_prompt      :103       (when set)
memory blocks               :112-159   (when enabled)
► strategy.instruction_blocks(origin, messages)      ← inserted here
    topic index    "OTHER TOPICS — not in this thread..."   every inference
    transition     "TOPIC TRANSITION: ..."                  while announce_pending
module blocks               :161-179
tool_instructions           :181-190   (when tools)
```

After the memory blocks and before module blocks, as the implementation doc
specifies — modules keep seeing the fullest context, and the documented block
ordering is otherwise untouched. `AgenticContextEngineer` gains the
`context_strategy` constructor argument (default `None` → no insertion; the
subagent composition at `bootstrap.py:426` passes nothing and is untouched).

What the model sees as messages: `[system heads-up (preamble)] + [active topic's
turns, flattened, sequence order] + [this turn's accumulating messages]`. The
`conversation` list the loop mutates (`agent.py:409` onward) is exactly this frame,
because the initial build comes from the strategy and every appended message is
also persisted into the open turn — the in-memory list and the persisted topic view
cannot diverge.

### 6.3 Engine changes in `AgentRuntime` — the complete list

1. Constructor: `context_strategy: ContextStrategy | None = None`; `None` means
   `FlatContextStrategy(session_service)`, so every existing constructor call —
   including tests building engines directly — keeps today's behaviour.
2. `_build_conversation` (`agent.py:969`) delegates to
   `strategy.build_conversation`.
3. Every persistence call in the turn merges `**strategy.message_scope(...)` into
   the payload dict: the user save (`:378`, `:387`), instruction saves (`:488`,
   `:498`), the final assistant save (`:627`), and the batched tool turn
   (`:868`). For the flat strategy the merge adds nothing.

That is the whole diff. The loop, tool inversion, confirmation, cancellation,
instruction draining (`apply_pending_instructions` and its stale-response discard
at `:622`), yield handling, and usage accounting are untouched — they operate on
`conversation` and the save path, both of which the strategy already shaped.

### 6.4 Turn-aware persistence

`_save_messages_locked` (`session_service.py:844`) is the one append site
(`:915`), already under the session lock. New routing, in order:

```text
resolved_agent.topic_graph is None      -> append to agent.messages (today, unchanged)
payload has no turn_scope marker        -> append to agent.messages  # flat engine writing
                                                                     # into a flat agent
open_turn_id set                        -> append to that TurnRecord.messages
role == system, graph empty             -> append to preamble                    (§5.5)
otherwise                               -> open implicit turn in active topic    (§5.4),
                                           append there
```

Companion changes, all mechanical uses of `AgentRecord.iter_messages()` (defined in
the implementation doc §4.3):

- `save_message_once`'s duplicate scan (`session_service.py:812`–`826`) and
  `_collect_information_ids` (`:1154`) walk `iter_messages()` — otherwise
  idempotent replays would double-append into a topic agent.
- `SessionRecord.from_dict`'s info-id uniqueness validation
  (`domain/models.py:389`–`401`) walks `iter_messages()` too. The implementation
  doc's file list misses this one; without it every persisted topic session fails
  validation on load.
- `list_messages` (`session_service.py:945`) keeps returning the flat merged view
  via `iter_messages()` — it is the transcript reader for the flat views (§2.1 of
  the implementation doc), no `topic_id` parameter needed: topic-scoped reads go
  through the strategy and `TopicService`, not through the general reader.

`TopicService` itself is a façade over `SessionService` — every graph mutation is
one locked session read-modify-write, exactly as the implementation doc's §12
argues. It holds no state of its own.

---

## 7. One turn, end to end

```text
user msg ──> RUN_MESSAGE ──> host RuntimeObject.start_operation
                               │
                               ▼
              SessionTurnScaffold.__call__
                begin_turn_recovery(signature S)
                triage (first user message only)
                TopicAgentTurnExecutor._run_turn
                  classify ────────────── 1 bounded model call (skipped: reuse by S)
                  apply_assignment ────── fold summary if a node deactivates
                  │                       (1 bounded call, only on fold)
                  ▼
                engine.run_message
                  save user msg ────────────────> open turn (message_scope)
                  strategy.build_conversation ──> preamble + active topic turns
                  loop ×N:
                    prepare_context ────────────> + index block (+ transition once)
                    complete_context
                    tools / saves ──────────────> open turn
                  final assistant save ─────────> open turn
                finally: close_open_turn(status), finish_turn_recovery(S),
                         retire inbox
                _emit_close ──> SESSION_UPDATED (+ topic_status, §9) + RUN_RESPONSE
```

Model calls per user turn: `continue` = 1 + N; split/fold = 2 + N; flat kind = N.
The implementation doc's §13 cost analysis applies unchanged; where the numbers are
recorded is §10.

**Concurrency.** Graph writers are the turn worker (assign, fold, close, rollback)
and the shell-execution runtime thread (`topic_expand`). Both go through
`TopicService` → `SessionService` under its lock, so interleavings serialize. A
`topic_expand` racing a fold is benign: expand reads the node and appends usage
metadata; fold rewrites `summary` and `status`; neither moves turns. Rollback moves
turns but runs only from the turn worker between inferences, never concurrently
with itself.

---

## 8. Crash windows

`turn_signature` (= `runtime_context.key.signature`) is the idempotency key
throughout. `_recover_active_turns` (`session_service.py:1074`) replays an
unfinished turn with the same signature; each window below must land in a correct
state under that replay.

| Crash after | State on disk | Replay behaviour |
| --- | --- | --- |
| `begin_turn_recovery`, before classify | no turn, no graph change | classify runs — first time, not a retry |
| classify, before `apply_assignment` commits | no turn (assignment was one locked write that never landed) | classify runs again; at most one wasted bounded call |
| `apply_assignment` | open `TurnRecord` with signature S, empty | `apply_assignment` finds S → reuse, **no reclassification**; empty turn fills |
| user-message save | open turn holds the user message | `save_message_once` with the input's `info_id` (`agent.py:378`) dedupes via the turn-walking scan (§6.4) |
| mid-loop tool turn | open turn holds a complete provider turn (batched save, `agent.py:868`) | loop resumes from the persisted frame; pairing invariant held by the batch |
| final save, before `close_open_turn` | complete turn still marked open | recovery closes stale open turns whose signature has no live operation: non-empty → closed `interrupted` (announce flag kept, so any pending transition re-narrates); empty → deleted |
| `close_open_turn`, before `finish_turn_recovery` | consistent; only recovery bookkeeping dangles | `finish_turn_recovery` path unchanged |

Startup recovery re-creates session hosts through the same
`build_session_host_module(session.host_kind)` selector (§4.2), so a rehydrated
topic session gets a topic host by construction — the kind is on the session
record, not in any runtime memory.

---

## 9. What frontends see

Nothing new, which is the point (implementation doc §§4.4, 10 — confirmed against
the actual handlers):

- **History and resume.** There is no `_handle_session_history`; resume history is
  the `messages=tuple(...)` payload inside `_handle_session_resume`
  (`orchestrator.py:1815`–`1825`), and the session picker reads
  `_main_agent(session).messages` five times in `_handle_session_list`
  (`:1699`–`:1749`). All of these switch to `iter_messages()`; the
  `_is_visible_chat_message` filter (`:3063`) applies unchanged. The
  `SESSION_RESUMED` agents payload uses `to_dict(flatten_messages=True)` so
  `aiix_interface/protocol.py` keeps reading `agents[].messages` untouched.
- **Live turn status.** `close_open_turn` writes
  `session_metadata["topic_status"] = {topic_id, title, assignment, topic_count,
  overhead}` before the base scaffold's `_emit_close` emits `SESSION_UPDATED`
  (`agent_turn.py:282`–`287`), so topic state rides an existing payload. No
  `PortDataType`, no `event_contract` change, no `GatewayClient` change; CLI/TUI
  rendering of the key is optional and independent.

---

## 10. Cost accounting

The classifier and summarizer calls return usage that must not vanish. Deviation
§11.5: overhead does **not** feed the engine's `_update_conversation_status`
(`agent.py:1271`) — that method is engine-owned and runs at turn end with the
engine's own snapshots; splicing executor-side numbers into it would give one
metadata key two writers on two threads. Instead:

- `TopicService.record_overhead` accumulates
  `{overhead_model_calls, overhead_total_tokens}` under
  `session_metadata["topic_status"]["overhead"]` in its own locked write, after
  classification and after each fold.
- One writer per key: the engine owns `conversation_status`, the topic layer owns
  `topic_status`. Frontends read both from the same `SESSION_UPDATED` payload, so
  the feature's price is visible beside the session's normal usage.

---

## 11. Deviations from `topic-context-implementation.md`

Each is a correction forced by verified source, not a preference.

1. **No `TopicAgentRuntimeModule` class.** Shared module + shared `PortDataType`,
   kind selected at `runtime_registry.create`. Forced by the sender sites and the
   `isinstance` drain check (§4.1). The doc's own goal — "`_handle_run_message`
   needs no change" — only holds this way.
2. **The strategy is stateless.** The doc's §5 protocol (methods take
   `session_id`/`runtime_id`) and §7 sketch (strategy constructed around a
   `TurnRecord`) contradict each other; the stateless form wins because the open
   turn must be re-resolvable after a crash and during drain-only turns (§6.1), and
   because it leaves `run_message`'s signature alone.
3. **Preamble instead of "heads-up in the first turn".** The heads-up exists before
   any turn can (`session_service.py:139`); parking it in turn 1 breaks when topic
   1 folds or is rolled away (§5.5).
4. **Implicit turns at the save boundary** rather than executor-side casing for
   drain-only/subagent inputs (§5.4). One rule at the single append site replaces
   three special cases, and makes "mid-turn input joins the open turn" a structural
   fact instead of executor behaviour.
5. **Overhead accounting lives in `topic_status`,** not inside
   `_update_conversation_status` (§10) — one writer per metadata key.
6. **`_session_runtime` loses its `kind` parameter** instead of resolving-and-
   comparing (§4.2): all seven callers mean "the session's host".
7. **Two additions to the change list** the doc missed: the kind branch in
   `_submit_background_result` (`orchestrator.py:2401`) and the info-id walk in
   `SessionRecord.from_dict` (`domain/models.py:389`) (§6.4). And one correction:
   there is no `_handle_session_history`; the resume handler carries history (§9).

Everything else in the implementation doc — records (§4), classifier contract (§6),
tools (§8), rollback semantics (§9), scoring (§11), configuration (§15), phases
(§16) — stands as written and is not re-specified here.

---

## 12. File-by-file delta (runtime layer)

Supersedes the runtime rows of the implementation doc's §14; record/tool/prompt
rows there are unchanged.

**New**

| File | Contents |
| --- | --- |
| `src/aiix/runtime/context_strategy.py` | `ContextStrategy`, `FlatContextStrategy`, `TopicContextStrategy` (§6.1) |
| `src/aiix/orchestration/topic_agent_turn.py` | `TopicAgentTurnExecutor` (§5.2) |
| `src/aiix/runtime/topic_service.py` | `TopicService`: `apply_assignment`, `close_open_turn`, `rollback`, `record_overhead`, expand/note handlers — façade over `SessionService` |

**Changed**

| File | Change |
| --- | --- |
| `domain/models.py` | host-kind sets; `SessionRecord.host_kind`; `AgentRecord.topic_graph` + `iter_messages()` + `to_dict(flatten_messages=)`; `from_dict` info-id walk; schema bump (v10 → v11, hard cutover per `AGENTS.md`) |
| `runtime/agent.py` | the three-point diff of §6.3, nothing else |
| `runtime/agentic_context_engineering.py` | `context_strategy` argument; insertion point of §6.2 |
| `orchestration/agent_turn.py` | extract `SessionTurnScaffold`; `AgentTurnExecutor` keeps its behaviour via `_run_turn` (§5.1) |
| `orchestration/session_service.py` | `create_session(host_kind=)`; save routing of §6.4; recovery close rule of §8; `iter_messages()` in `list_messages` and the dedupe scans |
| `orchestration/orchestrator.py` | §4.2's four mechanical changes; `iter_messages()` + `flatten_messages=True` in list/resume handlers (§9) |
| `bootstrap.py` | §4.3 composition; `ApplicationContext` fields + `build_session_host_module` |

`runtime/runtime_modules.py`, `orchestration/ports.py`, `event_contract.py`,
`gateway_client.py`, `aiix_interface/protocol.py`, and both frontends: **untouched**.

---

## 13. Runtime-level test plan

Additions to the implementation doc's §17, all mock-backed under
`scripts/test_*.py`:

- `test_topic_runtime.py` —
  **Phase-1 equivalence**: a `topic_agent` session driven with the test hook (every
  turn → topic 1, classifier disabled) produces byte-identical `SESSION_RESUMED`
  payloads, session-list summaries, and replay artifacts to an `agent` session on
  the same scripted inputs. This proves §4–§6 are invisible before classification
  exists, and it is the gate for Phase 2.
  Plus: host-kind selection creates the right module pair; `_session_runtime`
  resolves both kinds; a package built with `AgentRuntimeModule.PortDataType`
  reaches a topic host's engine (the §4.1 guarantee); a background result reaches a
  topic host (`_submit_background_result`).
- `test_topic_turn_executor.py` — classify gate (`origin`, empty content, drain
  wake); `turn_signature` reuse skips reclassification; `close_open_turn` status
  stamping and announce-flag rules; interrupted turn re-narrates; implicit turn on
  mid-turn instruction and on post-yield subagent report; preamble routing at
  session creation.
- `test_topic_recovery.py` — every row of §8's table, driven by killing the turn at
  each window; startup rehydration builds a topic host from the persisted kind.
- Existing suites per `AGENTS.md`: `test_subagent_context.py` (subagents always
  flat), `test_replay_module.py` (existing replays byte-stable; one new
  `topic_agent` case with the mock classifier branch), `test_runtime_recovery.py`,
  and the full regression pass — `domain/models.py`, `session_service`, and the
  orchestrator are all touched.

---

## 14. Open points

**14.1 Post-yield reports and pivots.** An implicit turn homes a late subagent
report in the *active* topic (§5.4). Correct fix when it matters: the report
answers a known request signature; map it to the delegating turn and open the
implicit turn in that turn's topic. Deferred until real transcripts show pivots
mid-delegation actually occur.

**14.2 Retiring the `kind` distinction in `_find_runtime_by_kind`.** Once both host
kinds resolve identically (§4.2), callers asking for `"agent"` by literal are
really asking for "my session's host"; a later cleanup could rename the capability
(`"session_host"`) and drop the per-kind aliasing. Not worth a schema ripple now.

**14.3 Whether `SessionTurnScaffold` absorbs triage.** First-message triage is
currently in the base (`agent_turn.py:216`). If the flat kind is ever retired
(implementation doc §19.3), triage and classification could merge into one
first-turn call. Keep them separate until then; they answer different questions on
different schedules.
