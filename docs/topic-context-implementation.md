# Topic-based context — implementation design for AIIX

This document turns `topic-based-context-design.md` into a concrete implementation
plan against the code that exists today. It is written the way `ace.md` is: facts
found in the source first, then the decisions that follow, then exact files, records,
and wiring.

**This revision supersedes the first draft.** That draft modelled a topic as a set of
contiguous *spans* over one flat transcript. That was wrong: it cannot express a
classifier that assigns each incoming message to the best-fit node out of all nodes,
because consecutive turns can then land in different topics and come back. This
revision uses explicit assignment and topic-owned turns, and isolates the whole
workflow behind a new agent runtime kind.

Every file path, class, and field named below either exists today (and is cited) or is
new and marked **new**. Nothing here has been implemented.

---

## 1. What the current code permits

| Fact | Source | Consequence |
| --- | --- | --- |
| A session hosts exactly one runtime kind, and the set is a one-element frozenset | `domain/models.py:19` `SESSION_HOST_RUNTIME_KINDS = frozenset({"agent"})` | A second session-host kind is an additive change. `topic_agent` can carry a different record shape and a different turn workflow **without touching the existing flat agent at all.** This is the boundary. |
| `AgenticContextEngineer` receives the message list and passes it through untouched into `CanonicalInferenceContext.messages` | `runtime/agentic_context_engineering.py:196`, called from `runtime/agent.py:582` | The topic view is converted into a canonical context here. `model_gateway` and every provider adapter stay untouched — they only ever see a finished `CanonicalInferenceContext`. |
| A module's only writable surface into canonical context is `InstructionBlock`, and a module receives no model gateway | `modules/manager.py:273`, `ModuleHostContext` at `modules/manager.py:184` | Topic context cannot be a module: it must replace messages, and it must run its own inference. Core work. |
| A second model pass over the incoming user message already exists and has a home | `runtime/triage.py`, invoked from `orchestration/agent_turn.py` `_run_initial_triage` | Step 1 classification is a sibling of triage: same `complete_for_session` call, same JSON-with-fallback discipline. No new inference plumbing. |
| A mid-turn user message is queued as a `SESSION_INPUT` instruction and applied inside the run loop | `orchestration/orchestrator.py:2565`, `runtime/agent.py:443` | A mid-turn message joins the turn already in flight — and therefore its topic. Under this design that is principled rather than a workaround (§7.3). |
| The frontend rebuilds its transcript from the serialized agent records on resume | `aiix_interface/protocol.py:517`, `:553` reading `agents[].messages` | The wire shape of an agent record is a public contract with the frontend. §4.4 keeps it unchanged so no frontend code moves. |

---

## 2. Core decision: topics own turns; the flat views are derived

A **turn** is one user message plus every message the agent loop produces in response
to it — assistant messages, tool calls, tool results. A turn is the unit of
classification, the unit of ownership, and the unit of rollback.

```text
AgentRecord (topic_agent kind)
  topic_graph
    next_sequence: 13
    active_topic_id: top_4
    topics
      top_1 ─ turns[ seq 0, seq 1, seq 5 ]
      top_4 ─ turns[ seq 2, seq 6, seq 7 ]     <- active
      top_5 ─ turns[ seq 3, seq 4 ]            <- subtask_of top_4
    edges
      top_5 --subtask_of(0.72)--> top_4

topic view   = one node's turns, flattened in list order
visible chat = every node's turns, merged by `sequence`, flattened
```

Three properties fall out, and all three are requirements rather than conveniences:

- **Every message is explicitly marked.** No resolution algorithm, no anchors, no
  derived membership. A turn is in exactly one node because it is stored in it.
- **Rollback is `target.turns.append(source.turns.pop(i))`.** Whole turns move; nothing
  is rewritten, no `info_id` changes, no message is duplicated or deleted. This is the
  operation the source design's §6 asks for, expressed literally.
- **A provider turn can never be split.** `tool_calls` and their `tool_result`s are
  assigned together with the user message that triggered them, because assignment
  happens at turn granularity and never at message granularity. The pairing invariant
  the Anthropic and OpenAI adapters depend on holds structurally.

`sequence` is a monotonic integer assigned when a turn opens, held in
`topic_graph.next_sequence`. It exists so the merged visible-chat view is exact by
construction rather than by timestamp comparison.

### 2.1 What the flat views are and who needs them

Two things outside the model still need the conversation as one ordered list. Neither
is the canonical context.

| Consumer | Needs | Source |
| --- | --- | --- |
| Frontend transcript on session open | Visible chat messages, all topics, in order | `orchestrator.py:1815` `_handle_session_history` |
| Session picker (preview, latest role, counts) | Same, plus `reversed(...)` | `orchestrator.py:1699`–`1745` `_handle_session_list` |

Both filter through `_is_visible_chat_message` (`orchestrator.py:3063`) — user messages
and final agent replies only. Tool results, the system heads-up, and tool-call
structure are not needed by either. A user scrolling a past session wants their whole
conversation, not the active topic, so this cannot be served by the topic view.

**Replay is not on this list.** `ReplayProducer` records only user inputs
(`replay_producer.py:187`) and final model responses (`replay_producer.py:155`); it
never records the context sent to the model. The context format is invisible to it. It
reads `agent.messages` today only because that is where those two streams currently
live, and it needs one line changed (§14).

Both flat views are produced by `AgentRecord.iter_messages()` (§4.3): collect turns
from every node, sort by `sequence`, flatten each turn's messages in list order.
Because `sequence` is assigned at turn open and never reused, the merge is total and
deterministic.

---

## 3. The boundary: a `topic_agent` runtime kind

The whole workflow lives behind a second session-host runtime kind. This is what makes
the two context styles switchable, and it is a stronger boundary than a config flag
because the two kinds share no turn executor, no record shape, and no context path.

```python
SESSION_HOST_RUNTIME_KINDS = frozenset({"agent", "topic_agent"})   # domain/models.py:19
```

`SessionRecord` gains `host_kind: str = "agent"`, set at `SESSION_CREATE` and never
changed for the life of the session. It selects everything downstream:

| | `agent` (today) | `topic_agent` (new) |
| --- | --- | --- |
| Runtime module | `AgentRuntimeModule` | **new** `TopicAgentRuntimeModule` |
| Turn executor | `AgentTurnExecutor` | **new** `TopicAgentTurnExecutor` |
| Record transcript | `AgentRecord.messages` | `AgentRecord.topic_graph` |
| Context strategy | **new** `FlatContextStrategy` | **new** `TopicContextStrategy` |
| Inference per user message | the agent loop | classification, then the agent loop |

The engine is **not** forked. `AgentRuntime` (1367 lines: the loop, tool inversion,
confirmation, cancellation, instruction draining, usage accounting) is shared by both
kinds. Exactly two things differ, and both are injected — see §5.

Orchestrator changes to admit the second kind, all small:

- `_ensure_session_runtimes` (`orchestrator.py:2047`) selects the module by
  `session.host_kind` instead of hardcoding `AgentRuntimeModule`.
- `_session_runtime` (`orchestrator.py:2248`) currently raises for any kind but
  `"agent"`; it resolves the session's host kind instead.
- `_find_runtime_by_kind` (`orchestrator.py:1005`) passes the session's host kind
  rather than the literal `"agent"`.

`TopicAgentRuntimeModule.PortDataType` carries the same two members as
`AgentRuntimeModule` (`SESSION_INPUT`, `UPDATE`) because it is the same kind of session
host with the same inbox semantics. `_handle_run_message` needs no change: it resolves
the session's host runtime and sends `SESSION_INPUT` either way.

---

## 4. Records

### 4.1 `TurnRecord` — **new**, in `domain/models.py`

```json
{
  "turn_id": "turn_a91c",
  "sequence": 12,
  "turn_signature": "sig_turn_90",
  "created_at": "2026-08-31T14:02:11.481932Z",
  "assignment": {
    "kind": "subtopic",
    "confidence": 0.78,
    "source": "model",
    "rationale": "Asks about spool directory naming, a detail of the signature work."
  },
  "messages": [ MessageRecord, ... ]
}
```

`turn_signature` is the idempotency key: a turn replayed after a crash by
`_recover_active_turns` (`session_service.py:1074`) reuses the existing record rather
than opening a second one.

`assignment` records what the classifier decided and why. It is what makes a
misclassification auditable after the fact, and it is rewritten in place when a turn is
moved by a rollback.

### 4.2 `TopicNode` and `TopicEdge` — **new**, in `domain/topics.py`

```json
{
  "topic_id": "top_4",
  "title": "Key the shell job spool by signature",
  "status": "active",
  "created_at": "...", "updated_at": "...",
  "turns": [ TurnRecord, ... ],
  "summary": {
    "goal": "What the topic is about and what the user wants to achieve.",
    "approach": "What has been done and what has been tried.",
    "results": "Outcomes and conclusions reached.",
    "generated_at": "...",
    "covers_through_sequence": 11
  },
  "abstract": "Key the shell job spool by signature - durable identity is the signature.",
  "metadata": {
    "completion": "in_progress",
    "revisit_count": 2,
    "importance": 0.62,
    "key_points": [
      {"text": "User wants durable identity to be the signature everywhere.",
       "kind": "preference", "state": "candidate", "at_sequence": 7}
    ],
    "exclusions": [
      {"direction": "Give each job its own runtime record.",
       "reason": "Jobs are manager-owned work, not runtimes.", "at_sequence": 9}
    ],
    "usage": [
      {"at_sequence": 14, "trigger": "agent_expand", "reason": "need the rejected design",
       "used": "exclusion:0", "value": 0.8}
    ]
  }
}
```

`status` is one of `active`, `folded`, `completed`, `abandoned`, `merged`. `summary` is
`null` until the node first folds. `metadata.usage` is bounded to the last 32 entries —
it is a scoring input, not an audit log.

```json
{
  "from_topic_id": "top_5", "to_topic_id": "top_4",
  "relation": "subtask_of",
  "weight": 0.72,
  "signals": {"explicit": 1.0, "functional": 0.6, "semantic": null, "temporal": 0.9},
  "observations": 3, "last_seen_sequence": 14,
  "created_at": "...", "updated_at": "..."
}
```

`relation` is one of `subtask_of`, `related_to`, `blocks`, `supersedes`. At most one
edge per `(from, to, relation)`; a repeated observation updates in place and increments
`observations`. `signals.semantic` stays `null` until embeddings exist (§11.2), and
`weight` renormalizes over the signals actually present so a missing embedding does not
depress every edge.

The source design's rule is preserved exactly: **intrinsic properties in `metadata`,
relationships only on edges.**

### 4.3 `AgentRecord` — changed

```python
@dataclass(slots=True)
class AgentRecord:
    ...
    messages: list[MessageRecord] = field(default_factory=list)   # `agent` kind
    topic_graph: TopicGraph | None = None                         # `topic_agent` kind

    def iter_messages(self) -> Iterator[MessageRecord]:
        """Yield this agent's transcript in chronological order, whatever its shape."""
        if self.topic_graph is None:
            yield from self.messages
            return
        for turn in sorted(self.topic_graph.all_turns(), key=lambda t: t.sequence):
            yield from turn.messages
```

Exactly one of the two is populated. `iter_messages()` is the merge helper: it is the
single place the visible-chat views are reconstructed, and it is the only thing any
existing transcript consumer has to switch to.

### 4.4 Keeping the wire shape unchanged

`AgentRecord.to_dict()` is used for two different purposes: persistence (through
`SessionRecord.to_dict`) and the `SESSION_RESUMED` payload the frontend restores from
(`orchestrator.py:1802`). They must diverge:

```python
def to_dict(self, *, is_main: bool = False, flatten_messages: bool = False) -> dict:
```

- **Persistence** passes `flatten_messages=False`: a topic agent writes `topic_graph`
  and no `messages` key. Nothing is stored twice.
- **The wire** passes `flatten_messages=True`: a topic agent additionally emits a
  derived flat `messages` array from `iter_messages()`.

The result is that `SESSION_RESUMED` looks identical for both kinds, and
`aiix_interface/protocol.py` — which reads `agents[].messages` at `:517` and `:553` to
rebuild the frontend timeline — **needs no change at all.** Neither frontend learns
that topics exist.

### 4.5 Schema

`SESSION_SCHEMA_VERSION` is bumped once, a hard cutover per `AGENTS.md`
("Refactors use hard cutovers"; unsupported versions are ignored, not migrated). The
change is additive — `host_kind` on the session, `topic_graph` on the agent — so
existing flat sessions keep their exact shape and every checked-in replay in
`tests/replays/` stays valid.

The graph lives inside `session.json` rather than a sibling file, because under
ownership the graph *is* the transcript. There is nothing to separate.

---

## 5. The context strategy seam

Only two things differ between the two runtime kinds inside `AgentRuntime`. Both are
one injected collaborator, which is also the switch asked for in review.

```python
class ContextStrategy(Protocol):
    def build_conversation(self, session_id: str, runtime_id: str
                           ) -> list[CanonicalMessage]:
        """Return the model-facing message list for the next inference."""

    def message_scope(self, session_id: str, runtime_id: str) -> dict[str, object]:
        """Return the fields stamped onto messages persisted during this turn."""

    def instruction_blocks(self, origin: InferenceOrigin,
                           messages: tuple[CanonicalMessage, ...]
                           ) -> tuple[InstructionBlock, ...]:
        """Return context blocks that accompany those messages."""
```

`FlatContextStrategy` — `build_conversation` is today's
`session_service.list_messages(...)` conversion verbatim, `message_scope` is `{}`,
`instruction_blocks` is `()`. Behaviour is bit-for-bit what ships today.

`TopicContextStrategy` — `build_conversation` returns the active node's turns
flattened; `message_scope` returns `{"topic_id": ..., "turn_id": ...}` so
`_save_messages_locked` appends into the right turn; `instruction_blocks` returns the
folded index and, once, the transition block.

Wiring:

- `AgentRuntime._build_conversation` (`agent.py:969`) delegates to
  `strategy.build_conversation`.
- `AgentRuntime`'s `save_message` calls pass `**strategy.message_scope(...)`.
- `AgenticContextEngineer.prepare_context` appends `strategy.instruction_blocks(...)`
  after the memory blocks and before module blocks, leaving the block ordering
  documented in `docs/aiix.md` §10 otherwise unchanged.

The subagent composition (`bootstrap.py:426`) gets `FlatContextStrategy`
unconditionally, exactly as it gets `memory_service=None` today. Subagents are one-shot
and context-isolated; topics do not apply to them.

### 5.1 What the model sees

```text
[system]  environment heads-up
[user]    ... the active topic's turns, flattened, in sequence order ...
[agent]
[user:tool_result]
...
```

plus instruction blocks:

```text
OTHER TOPICS - not in this thread. Retrieve one with topic_expand(topic_id).

[top_1] completed   Key the shell job spool by signature
        Durable job identity became the signature; session_id is routing metadata only.
[top_2] in progress Anthropic adapter cost accounting
        Per-call usage lands in conversation_status; cached input tokens unhandled.
[top_5] completed   subtask of top_4 - spool directory naming
```

Bounded by `index_max_topics` (default 12), ordered by importance (§11.1), each
abstract clipped to `index_abstract_max_chars` (default 200). Edges surface only as the
short relation clause on a child line; the full edge set is scoring state, never prompt
state.

The system heads-up written by `_save_agent_start_heads_up` (`session_service.py:922`)
belongs to no topic. It is stored in the first turn and always prepended.

---

## 6. Step 1 — classification

**new** `src/aiix/runtime/topic_classifier.py`, built as a direct sibling of
`AgentTriageService`: same `model_gateway.complete_for_session` call, same JSON
extraction, same never-raise contract.

```python
@dataclass(slots=True)
class TopicRelation:
    topic_id: str
    relation: str        # subtask_of | related_to | blocks | supersedes
    strength: float
    signal: str          # explicit | functional


@dataclass(slots=True)
class TopicAssignment:
    kind: str                       # continue | subtopic | pivot | assign | rollback
    topic_id: str | None            # assign / rollback target; None for subtopic/pivot
    title: str                      # subtopic / pivot
    relations: tuple[TopicRelation, ...]
    rollback_turns: int             # rollback only
    confidence: float
    source: str                     # model | fallback | disabled
    rationale: str
```

Five outcomes, matching the workflow:

| kind | Meaning | Effect |
| --- | --- | --- |
| `continue` | Same topic as the active one | Open a turn in the active node |
| `subtopic` | A detail of the active topic | New node, `subtask_of` edge to active, becomes active |
| `pivot` | A different topic entirely | New node, becomes active |
| `assign` | Best fit is an existing node that is not the active one | That node becomes active, `revisit_count += 1` |
| `rollback` | The last N turns were misassigned | §9 |

Prompt asset: **new** `src/aiix/config/prompts/internal/topic_classifier.md`, loaded
through `PromptCollection` like `internal/triage_router`.

Model input, deliberately bounded — this is the cost control (§13):

- the active topic's title and three-part summary, if it has one,
- the last `classifier_recent_turns` (default 4) turns of the active topic, visible
  messages only,
- the full folded index (title plus abstract for every node — the classifier must be
  able to pick any node, so this is not truncated the way §5.1's display index is),
- the new user message.

Never the full thread.

Guards:

- Confidence below `assignment_confidence_threshold` (default 0.6) collapses to
  `continue`. A false split fragments the graph; a missed split costs one turn of
  wider context and the agent can still call `topic_expand`. The asymmetry is
  deliberate.
- An unknown `topic_id` collapses to `continue`.
- Any exception collapses to `continue`, degraded, and the turn proceeds.
- The first user message of a session opens topic 1 from the triage title with **no**
  model call.

### 6.1 Folding and summarization

A node folds when it stops being active. The three-part summary is produced by a
bounded call through **new**
`src/aiix/config/prompts/internal/topic_summarizer.md`, over that node's turns trimmed
to `summary_budget_chars` (default 6000 — the same budget concept
`config/agent_areas.json` already carries as `summary_budget`).

Summarization runs **only on a fold**, never on a `continue`. If it fails the node
folds with `summary = null` and an abstract from its title; the index still works,
`topic_expand` still returns the raw turns, and the summary is retried on the next fold
or expansion.

---

## 7. The turn executor

**new** `src/aiix/orchestration/topic_agent_turn.py` —
`TopicAgentTurnExecutor`, alongside the existing `AgentTurnExecutor` rather than
replacing it.

```python
def __call__(self, agent_engine, runtime_context, payload) -> None:
    session = self._session_service.get_session(payload.session_id)
    if payload.origin == "user" and self._should_run_initial_triage(session):
        self._run_initial_triage(...)                       # unchanged, title + area

    assignment = self._classifier.classify(...)             # step 1
    turn = self._topics.open_turn(                          # assign + open
        session_id=payload.session_id,
        assignment=assignment,
        turn_signature=runtime_context.key.signature,
    )
    strategy = TopicContextStrategy(self._topics, turn)

    result = agent_engine.run_message(...)                  # step 2, unchanged loop
```

Everything else in `AgentTurnExecutor` — recovery bracketing, the outbound sink, error
mapping, inbox retirement, instruction lifecycle — is identical and shared by lifting
it into a common base.

Three gates on classification:

1. **`payload.origin == "user"` only.** `_handle_run_message` also accepts
   `Source.SUBAGENT` and `Source.AGENT_RUNTIME` inputs — a subagent completion arrives
   as `role="user"`, `origin="subagent"`. Those continue the turn that delegated; they
   are never classified.
2. **`turn_signature` already present** → reuse that `TurnRecord`, do not reclassify.
3. **Mid-turn input joins the running turn.** A message queued while a turn is active
   takes the `SESSION_INPUT` instruction path and is applied at a safe checkpoint
   inside the loop (`agent.py:443`). It lands in the open `TurnRecord`, so it inherits
   that turn's topic. Under the span model this was a workaround; here it is what the
   structure already means.

---

## 8. Tools

The classifier owns assignment; the agent owns retrieval. Two authorities over
placement would make rollback ambiguous.

**new** `src/aiix/runtime/topic_tool.py` — `build_topic_tools(topic_service)` returning
`[(ToolDefinition, handler)]`, closure-bound like `build_delegate_tool`
(`delegate_tool.py:19`).

### `topic_expand`

```python
ToolDefinition(
    name="topic_expand",
    description="Retrieve another topic's full conversation by ID. Use when the "
                "current task depends on what was decided or tried there.",
    input_schema={
        "type": "object",
        "properties": {
            "topic_id": {"type": "string"},
            "reason": {"type": "string",
                       "description": "What you need from this topic. Recorded."},
        },
        "required": ["topic_id", "reason"],
    },
    concurrency_class="coordination",   # must not take the shell runtime's exclusive lock
    tool_group="local",
)
```

Registered in `main_tool_registry` for the definition and `exec_tool_registry` for
execution, as `start_subagent` is (`bootstrap.py:481`, `:487`), and **not** in
`subagent_tool_registry`. The default `runtime_kind="shell_execution"` routes it
through the existing shared tool runtime: no new runtime kind for tools, no new port
data type, no new inbox handler.

Returns the node's three-part summary plus its turns, clipped to `expand_max_chars`
(default 24000, newest-first). Side effects: append a `metadata.usage` entry, increment
`revisit_count`, rescore importance.

Because the tool result is persisted, the expansion lands in the **active turn**, and
so in the active topic. That is the right default — what you retrieved is now part of
what you are doing — but it is permanent growth in that node. Revisit with real
transcripts.

### `topic_note` (Phase 3)

`{kind: "exclusion" | "key_point", text, reason}` writes to the active node's metadata.
This is how the source design's "rejected directions, tagged with why, so the node can
be pruned later without losing the lesson" gets populated; otherwise exclusions only
ever come from the summarizer.

---

## 9. Rollback

The classifier returns `kind="rollback"`, a `topic_id`, and `rollback_turns` when the
user states an intent that fits an existing node better than the one recent turns were
put in ("no, that's a refinement of the design we did earlier").

`TopicService.rollback(target_topic_id, turn_count)`:

1. Take the last `turn_count` turns by `sequence` across the graph — capped at
   `rollback_window_turns` (default 3).
2. `target.turns.append(source.turns.pop(index))` for each, preserving `sequence`.
   Nothing is rewritten, no `info_id` changes, no message is copied or deleted.
3. Rewrite each moved turn's `assignment` to record the correction and its rationale.
4. If a source node is left with no turns and no inbound edge, delete it; if it has an
   inbound edge, mark it `merged` with `merged_into` so the edge does not dangle.
5. Make `target` active.

Because `sequence` is preserved, the visible-chat view is byte-identical before and
after a rollback. Only the topic view changes. That is the property that makes
rollback safe to do on a classifier's judgment.

The agent is told to say so. The transition block for a rollback names the target and
the relation:

```text
TOPIC TRANSITION: this message was read as a refinement of [top_2] "Anthropic adapter
cost accounting", so the last 2 turns have been moved there and that topic's thread is
now in context. Briefly say so in your reply, naming the topic, so the user can correct
you if this is wrong.
```

The block is injected while the newest turn has `announced == false`;
`TopicAgentTurnExecutor` clears the flag in its existing `finally`, so it appears for
that turn's inferences and never again. An interrupted turn leaves it set and
re-announces next turn, which is the desired behaviour. No new `PortDataType` and no
frontend change is needed for this.

---

## 10. Where topic state surfaces to frontends

`SessionUpdated.session_metadata` (`event_contract.py:302`) is already a free-form dict
carrying `conversation_status`, already emitted at the end of every turn through
`_emit_close`. Adding a key to the agent metadata —

```json
{"topic_status": {"topic_id": "top_4", "title": "...", "assignment": "subtopic",
                  "topic_count": 6}}
```

— reaches both frontends with no new `PortDataType`, no `event_contract` payload, no
`GatewayClient` change, and no entry in the cross-layer checklist in `AGENTS.md`. CLI
and TUI rendering of that key is optional and independent.

---

## 11. Scoring

### 11.1 Node importance

```text
importance = w_explicit   * explicit_reference_score
           + w_functional * functional_dependency_score
           + w_usage      * usage_value            # mean of metadata.usage[].value
           + w_recency    * recency_decay(last_sequence)
```

`usage_value` is the source design's central point: a topic name-dropped five times
scores below a topic expanded once and actually used. It is fed by `topic_expand`'s
`reason` and by the classifier's `functional` relation signal — both of which state
*why*, not just *that*. Recomputed on write, never on read.

### 11.2 Edge weight

Weighted sum over present signals, renormalized:

| Signal | Source | Default |
| --- | --- | --- |
| `explicit` | Classifier extracts a user statement of relation | 0.40 |
| `functional` | Classifier judges whether B unblocks or feeds A | 0.30 |
| `semantic` | Embedding distance between summaries | 0.20 |
| `temporal` | Sequence-distance heuristic | 0.10 |

**`semantic` is unavailable today.** `ModelGateway` (`model_gateway.py:130`) exposes
`complete`, `complete_for_session`, and `complete_context` — no embedding method, and
no adapter provides one. Shipping it means a **new** `EmbeddingGateway` port plus
per-adapter implementations plus a vector store. That is separate work and it is
deliberately Phase 4 — which is also the source design's own stated starting approach
("implement explicit signals + functional dependency via tailored prompts").

### 11.3 Pruning

When `len(topics) > max_topics` (default 64): drop `abandoned` and `merged` nodes below
`prune_below_importance`, oldest first, **lifting their `exclusions` onto the nearest
surviving neighbour by edge weight** so the lesson outlives the node. Edges below
`min_edge_weight` (default 0.15) with `observations == 1` are dropped.

**A node that owns turns is never pruned.** Pruning removes graph and summary state,
never conversation. If a node's turns are no longer wanted they must first be moved,
which is a rollback, which is explicit.

### 11.4 Memory candidates

`metadata.key_points[].state` starts at `candidate` and nothing auto-promotes.
Promotion into `SimpleMemoryService` (`runtime/memory.py`) is a Phase 4 hook, because
that service is itself still a scaffold for the user-profile and long-term layers
(`memory.py:38`, `:46`). An unvalidated promotion path into a scaffold would create the
second memory authority `docs/ACE.md` §15 warns against.

---

## 12. Concurrency, recovery, replay

**Locking.** Graph writes come from the turn worker (assignment, fold, rollback) and
the shell-execution runtime thread (`topic_expand`). Because the graph lives inside
`session.json`, every write already goes through `SessionService`, whose lock is held
across each read-modify-write (`docs/aiix.md` §9). `TopicService` is a thin façade over
`SessionService`, not a second persistence authority — this is the main advantage of
ownership over a sidecar file.

**Recovery.** `turn_signature` on `TurnRecord` makes turn opening idempotent, so a turn
replayed by `_recover_active_turns` (`session_service.py:1074`) reuses its record and
does not reclassify. A crash between classification and the first message leaves a turn
with an empty `messages` list, which `iter_messages()` skips and the next turn fills.
`begin_turn_recovery` / `finish_turn_recovery` are unchanged.

**Replay.** The mechanism is unaffected: the producer records user inputs and model
responses, not context. `replay_producer.py` switches its four transcript walks to
`iter_messages()`. Existing cases in `tests/replays/` were produced from `agent`-kind
sessions and stay valid. For new `topic_agent` cases, `MockModelGateway` gets a
deterministic branch keyed off a sentinel line in the classifier system prompt
(`TOPIC_CLASSIFIER_V1`), the way it already tells the subagent loop apart by tool names
(`mock_gateway.py:57`) — without it the classifier silently falls back to `continue` on
every mock turn and the step-1 path is never exercised.

---

## 13. Cost

Per user message, with `N = 1 + tool round-trips` in the agent loop:

| Turn kind | Model calls |
| --- | --- |
| `agent` kind (today) | N |
| `topic_agent`, `continue` | 1 + N |
| `topic_agent`, split or fold | 2 + N |

On a pure question (`N = 1`) that is +100% calls. On a tool-using turn (`N = 6`) it is
+17%. In tokens it is smaller again in both cases, because the classifier's input is
bounded (active summary, last 4 turns, index) while each of the N calls carries the
full active thread — and those N calls are where the saving lands, since each now
carries one topic instead of the whole session.

Two things keep it controllable and measurable:

- **`classifier_model`**, resolved through the existing `ModelCatalog` by passing a
  session-config copy with `model` overridden to `complete_for_session`. An empty
  string means "use the session model".
- **Accounting.** `complete_for_session` returns usage that triage currently discards.
  Step 1 and the summarizer feed `_update_conversation_status` (`agent.py:1271`) under
  separate `overhead_model_calls` / `overhead_total_tokens` keys, so the price of the
  feature is visible beside everything else rather than hidden inside it.

---

## 14. File-by-file change list

**New**

| File | Contents |
| --- | --- |
| `src/aiix/domain/topics.py` | `TopicNode`, `TopicEdge`, `TopicGraph`, `TOPIC_GRAPH_SCHEMA_VERSION` |
| `src/aiix/runtime/topic_graph.py` | Pure rules: open turn, fold, relate, rollback, score, prune. No I/O. |
| `src/aiix/runtime/topic_service.py` | `TopicService` façade over `SessionService` |
| `src/aiix/runtime/topic_classifier.py` | `AgentTopicClassifier`, `TopicAssignment`, `TopicRelation` |
| `src/aiix/runtime/context_strategy.py` | `ContextStrategy` protocol, `FlatContextStrategy`, `TopicContextStrategy` |
| `src/aiix/runtime/topic_tool.py` | `build_topic_tools` |
| `src/aiix/runtime/model_json.py` | `extract_json_object`, lifted out of `triage.py` |
| `src/aiix/orchestration/topic_agent_turn.py` | `TopicAgentTurnExecutor` |
| `src/aiix/config/prompts/internal/topic_classifier.md` | Step 1 prompt |
| `src/aiix/config/prompts/internal/topic_summarizer.md` | Three-part fold prompt |
| `docs/topic-context.md` | Subject document |
| `scripts/test_topic_graph.py`, `test_topic_context.py`, `test_topic_classifier.py` | See §15 |

**Changed**

| File | Change |
| --- | --- |
| `domain/models.py` | `SESSION_HOST_RUNTIME_KINDS`; `SessionRecord.host_kind`; `TurnRecord`; `AgentRecord.topic_graph`, `iter_messages()`, `to_dict(flatten_messages=...)`; schema bump |
| `runtime/runtime_modules.py` | `TopicAgentRuntimeModule` |
| `runtime/agent.py` | `_build_conversation` delegates to the strategy; `message_scope` on saves; `overhead_*` accounting |
| `runtime/agentic_context_engineering.py` | `context_strategy` argument; append `instruction_blocks(...)` |
| `runtime/triage.py` | Use the shared `extract_json_object` (hard cutover) |
| `runtime/mock_gateway.py` | Deterministic `TOPIC_CLASSIFIER_V1` branch |
| `orchestration/session_service.py` | Turn-aware `_save_messages_locked`; `list_messages(..., topic_id=None)`; `_collect_information_ids` walks turns; `create_session(host_kind=...)` |
| `orchestration/orchestrator.py` | Host-kind selection in `_ensure_session_runtimes`, `_session_runtime`, `_find_runtime_by_kind`; `iter_messages()` in `_handle_session_list` and `_handle_session_history`; `flatten_messages=True` in `_handle_session_resume` |
| `orchestration/agent_turn.py` | Lift the shared turn scaffolding into a base class |
| `inference_context.py` | `iter_messages()` |
| `aiix_test/replay_producer.py` | `iter_messages()` in four walks |
| `bootstrap.py` | Build classifier, topic service, both strategies; select by host kind; register topic tools in main and exec registries |
| `config/default_config.json` | `core.topic_context` block |
| `docs/aiix.md`, `AGENTS.md` | §4.1 runtime kinds, §9 session record, §10 ACE; new routing row |

`orchestration/ports.py`, `orchestration/event_contract.py`, `gateway_client.py`,
`aiix_interface/protocol.py`, and both frontends are **untouched** — the consequence of
§3 (the new kind reuses `SESSION_INPUT`), §4.4 (the wire shape is preserved), and §10
(topic state rides in existing metadata).

---

## 15. Configuration

`core.topic_context`, read at composition:

```json
{
  "classifier_model": "",
  "assignment_confidence_threshold": 0.6,
  "classifier_recent_turns": 4,
  "summary_budget_chars": 6000,
  "index_max_topics": 12,
  "index_abstract_max_chars": 200,
  "expand_max_chars": 24000,
  "rollback_window_turns": 3,
  "max_topics": 64,
  "edge_weights": {"explicit": 0.4, "functional": 0.3, "semantic": 0.2, "temporal": 0.1},
  "importance_weights": {"explicit": 0.3, "functional": 0.3, "usage": 0.3, "recency": 0.1},
  "min_edge_weight": 0.15,
  "prune_below_importance": 0.1
}
```

There is no per-session enable flag. The switch is `host_kind` at `SESSION_CREATE`,
chosen once per session and immutable thereafter. A session is either a flat-context
session or a topic-context session; it never changes mid-life, which is what keeps the
record shape unambiguous.

---

## 16. Implementation phases

**Phase 1 — the kind and the shape, no classifier.**
`host_kind`, `TurnRecord`, `AgentRecord.topic_graph` and `iter_messages()`,
`TopicAgentRuntimeModule`, the orchestrator host-kind selection, both context
strategies, turn-aware persistence, and the four consumer switch-overs. Topics are
opened by an explicit test hook, so every turn goes to topic 1. Zero model calls added.

The exit criterion is exact: **a `topic_agent` session with one topic must produce
byte-identical frontend history, session list, and replay artifacts to an `agent`
session given the same inputs.** That proves the shape change is invisible where it
must be, before any classification is layered on.

**Phase 2 — classification.**
`AgentTopicClassifier`, both prompts, `TopicAgentTurnExecutor`, folding and
summarization, the folded index block, `topic_expand`, the mock-gateway branch.

**Phase 3 — rollback and agency.**
`rollback` assignment kind, `TopicService.rollback`, transition narration,
`topic_note`, usage logging, `topic_status` in session metadata, overhead accounting.

**Phase 4 — scoring and beyond.**
Importance and edge scoring, pruning, memory-candidate promotion, and separately the
`EmbeddingGateway` port for the `semantic` signal.

---

## 17. Testing plan

Mock-backed, no live credentials, following the `scripts/test_*.py` convention.

- `test_topic_graph.py` — turn open/assign/fold; rollback preserves `sequence` and
  moves whole turns; a node owning turns is never pruned; exclusions survive pruning;
  edge weight renormalizes when `semantic` is null.
- `test_topic_context.py` — **the Phase 1 equivalence test above**; `iter_messages()`
  ordering across interleaved nodes; a reconstructed topic thread is a valid provider
  payload (every `tool_result` has its `tool_calls` parent); the persisted record
  carries no duplicated `messages` while the wire payload does; a mid-turn message
  lands in the open turn.
- `test_topic_classifier.py` — JSON extraction including fenced output; unknown
  `topic_id` collapses to `continue`; below-threshold confidence collapses to
  `continue`; a gateway exception collapses to `continue`; `turn_signature`
  idempotency.
- Existing suites — `test_subagent_context.py`: subagents are unaffected and always
  flat. `test_replay_module.py`: existing replays unchanged, plus one `topic_agent`
  case. `test_runtime_recovery.py`: a `topic_agent` host rehydrates.
- The full regression pass per `AGENTS.md`, because `domain/models.py`,
  `session_service`, and the orchestrator are all touched.

---

## 18. Non-goals

- Cross-session topic graphs. The graph is per agent record, inside its session.
- Embedding-based semantic similarity in v1.
- Topic context for subagents.
- Automatic promotion of key points into long-term memory.
- Changing an existing session's `host_kind`, or migrating a flat session into topics.
- Deleting or rewriting messages. Turns move; messages never change.

---

## 19. Open points

**19.1 Do expansions stay expanded.** A `topic_expand` result persists in the active
turn indefinitely. Options: leave it, re-fold expansions when the node folds, or add a
`topic_collapse`. Leaning toward leaving it in v1 and revisiting with real transcripts.

**19.2 Summary freshness.** `summary.covers_through_sequence` makes staleness
detectable. Recommendation: a node that folds again after being revisited is
re-summarized over all its turns rather than patched, and old summaries are not
versioned.

**19.3 Where the flat `agent` kind ends up.** If `topic_agent` proves out, the flat kind
is either kept as the cheap path for short sessions or retired. Worth deciding before
Phase 3, because it determines whether `FlatContextStrategy` is a permanent product
surface or scaffolding.

**19.4 Overlap with `ace.md`.** The in-flight `ace.md` design defines a `TaskRecord`
with `status` in `{active, paused, superseded, ...}` and `transition.type` in
`{initial, pivot, return, ...}` — pivot/return segmentation, as a module, over the same
conversation. It cannot remove messages from the thread, so the two are not
interchangeable, but they should not both own segmentation. Recommendation: if
`topic_agent` is built it becomes the segmentation authority and `ace.md` §4.1/§4.2 are
dropped in favour of reading topic state, while `ace.md`'s orthogonal parts
(`FactRecord`, `SatisfactionRecord`) stay as designed.
