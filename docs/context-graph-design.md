# Context graph — design

Status: **phases 1–7 implemented.** Graph records live in
`src/aiix/domain/context_graph.py`, the indexer in `domain/context_indexer.py`, the
lens in `runtime/context_lens.py`, and `ContextSnapshot` in
`domain/context_snapshot.py`. Every agent carries a graph: topic sessions their
topics, normal-engine main agents and every subagent the degenerate `top_root`
policy, and all of them job and subagent nodes. The live viewer
(`/debug.context.show`) draws each agent's graph. Tests:
`test_context_graph.py`, `test_context_lens.py`, `test_topic_attachments.py`.
§9 marks each gap resolved or still open; §10 records what each phase shipped.

This document designs a *context graph*
that replaces `CanonicalInferenceContext` as the canonical, provider-neutral
representation of what an agent knows at an inference. It generalizes the topic
graph (`domain/topics.py`) into a typed node/edge structure that also covers the
prompt, subagent delegations, and detached shell jobs.

Facts about today's code are cited; everything else is new.

---

## 1. What exists today

| Fact | Source | Consequence for the graph |
| --- | --- | --- |
| `CanonicalInferenceContext` is a flat snapshot: `instructions` (ordered `InstructionBlock`s), `messages` (`CanonicalMessage`s with `info_id`/`parent_id`), `tools`, `origin`, `target`, `options`. | `domain/inference.py` | The graph must still produce exactly this information for a provider: one system text, one linear message list, one tool list. |
| Every adapter consumes the context only through `canonical_gateway_inputs` → `(messages, tools, system_prompt)`. | `runtime/model_gateway.py:120` | There is already one lowering function. It becomes the graph's *projection* (§6); adapters do not need to understand graphs. |
| `AgenticContextEngineer.prepare_context` is the single prompt-producing boundary. Instruction order: working area → behavior guide → memory rules → behavior memory → instruction file → fallback prompt → topic frame → conversation memory → module blocks → tool instructions. | `runtime/agentic_context_engineering.py:90` | That ordered list is the *prompt node* (§4.1). Its three parts already exist; they are just not separated. |
| A topic owns no messages: it owns `TopicSegment`s, views over the append-only transcript. One ACTIVE topic, one open segment. Edges `subtask_of`/`relates_to`/`blocked_by`. | `domain/topics.py` | This is the pattern every node kind follows: **nodes index and summarize; the transcript and existing stores keep the content.** |
| Topic frame = active thread + `topic_index`/`topic_results`/`topic_guidance` blocks, recomposed every iteration. | `runtime/topic_context.py` | The projection rule for "folded siblings + active path" already works; it generalizes. |
| A subagent has its own `AgentRecord` and transcript in the same session; only a parsed completion (`critical_steps`, `result`, `references`, `confidence`) crosses to the parent as a `BackgroundResult`. | `runtime/subagent.py:57`, `:497` | The subagent node's *inner subgraph* is the child record's own graph, referenced by `runtime_id`, not copied. |
| A detached job's durable identity is its originating tool-call signature; spool `sessions/<sid>/temp/<signature>/` holds manifest, logs, result, heartbeat. Start/status/wait/read/cancel are ordinary tool calls; completion arrives as an `UPDATE` message in the owner's transcript. | `docs/aiix.md` §8, `runtime/shell_job_store.py` | A job leaves 2..N exchanges scattered in the transcript plus a spool. The job node claims those exchanges and points at the spool. |
| Retention may delete inactive spool artifacts. | `runtime/runtime_retention.py` | A job node cannot depend on its spool to render its result (§9 gap G8). |
| Anthropic tool-loop continuation replays thinking only when the new request extends the previous payload's messages. | `runtime/anthropic_gateway.py:116` | Nothing inside the in-flight tool loop may be refolded (§7.2). |
| Shell tool arguments have no name/label field. | `runtime/shell_tool.py:31` | "Job name" has no source today (gap G9). |

---

## 2. Core decisions

**D1 — Three layers, one graph.**

```text
ContextGraph            durable, per agent record, mutated under the SessionService lock
   │ snapshot(lens)
   ▼
ContextSnapshot         frozen, one per inference; replaces CanonicalInferenceContext
   │ project()
   ▼
ProjectedRequest        (system_text, messages, tools) — what adapters translate
```

The graph is what is persisted and reasoned about. The snapshot is the graph plus a
*lens*: the fold level chosen for every node at this inference, with origin, target,
and options. The projection is a pure, deterministic function of the snapshot; it is
today's `canonical_gateway_inputs` grown a graph walk. Dumps, the live context viewer,
and the mock agent read the snapshot; adapters read only the projection.

**D2 — Nodes reference, they do not copy.** The transcript stays the single
append-only source of truth for messages. Nodes hold identity, attributes,
summaries, and *references*: transcript spans (`info_id` ranges), claimed exchanges,
child agent records (`runtime_id`), job spools (`signature`). Folding, unfolding,
reparenting, and rollback stay metadata operations, as they are for topics today.
Recovery and replay semantics are unchanged because no message moves.

**D3 — Reuse existing identities as node IDs.** Topic `top_N`, subagent node =
child `runtime_id`, job node = job `signature`, prompt node = the fixed ID `prompt`.
No new ID table, and every existing correlation (job notifications, subagent
results, `recall_context` refs) already names its node.

**D4 — Containment is a tree; everything else is a graph.** Every node except the
root has exactly one *container* (`contains` edge). Containment alone decides
nesting ("subgraphs"), render order, and what folds with what. Semantic edges
(`subtask_of`, `relates_to`, `blocked_by`, `depends_on`, `references`,
`handed_off_to`) may form any shape, never affect order, and each has a defined
render effect (§5) — an edge with no render effect is not added.

**D5 — The leaf is the exchange, not the message.** The smallest unit a node can
claim, fold, or move is a provider-atomic *exchange*: one non-tool message, or one
assistant message together with **all** its tool results. This keeps
tool-call/result pairing valid by construction, exactly as topic transitions keep it
by restricting themselves to committed tool boundaries.

**D6 — Both engines use the graph (decided).** `normal_engine` becomes the degenerate policy:
one prompt node, one root topic that never folds, job and subagent nodes beneath
it. `topic_context_engine` is the classifier-driven policy that creates, folds, and
returns topics. The engine selects a *graph policy*, not a context representation,
so there is exactly one canonical context path (no parallel route).

**D7 — Refolding happens only at turn tops.** The lens may change a sealed node's
fold level only at a turn top (or the committed tool boundary that already permits a
topic transition). Within a turn the projection of everything before the turn's first
exchange is byte-stable. This protects provider prompt caching and Anthropic
thinking continuation.

**D8 — Hard cutover.** `CanonicalInferenceContext`, `InstructionBlock`, and
`TopicContextFrame` are removed once callers move. `CanonicalMessage`,
`CanonicalToolCall`, and `CanonicalToolDefinition` survive as leaf payload records
used by exchanges and the prompt node. `SessionRecord.topics` becomes
`AgentRecord.context_graph`, with a session schema version bump and no converter:
old sessions are ignored (G2).

---

## 3. Graph model

### 3.1 Common node shape

```python
@dataclass(slots=True)
class ContextNode:
    node_id: str                  # D3: reused identity
    kind: str                     # "prompt" | "topic" | "subagent" | "job" | "module.<id>.<kind>"
    title: str                    # one line, index-safe
    abstract: str                 # bounded; what a folded index line shows
    status: str                   # kind-specific vocabulary, validated by the kind
    created_at: str
    updated_at: str
    container_id: str | None      # D4: None only for the root
    attachments: NodeAttachments  # memory refs (§4)
    payload: dict[str, Any]       # kind-specific durable fields, typed by the kind
```

Every kind registers a `ContextNodeKind` with: a payload type, a status vocabulary,
a validator, and a renderer for each **fold level**:

| Fold level | Shows | Used for |
| --- | --- | --- |
| `hidden` | nothing | archived / budget-evicted nodes |
| `headline` | `[id] status — title: abstract` | the graph index |
| `summary` | headline + structured summary (topic goal/approach/results, subagent result, job outcome) | recent results, completed children of the active path |
| `expanded` | the node's own exchanges, with child nodes at *their* lens level | the active path |

`expanded` is recursive but each child carries its own level, so "expand the topic,
keep its job folded" is the default rather than a special case.

### 3.2 Exchanges

An exchange is not stored as a node record; it is a resolved reference:
`ExchangeRef(first_info_id, last_info_id)` covering one atomic group of transcript
messages (D5). Topic segments already resolve to transcript index ranges
(`resolve_segment_indices`); the resolver additionally groups them into exchanges.

A node's **content** is: its spans, minus exchanges *claimed* by a descendant node,
interleaved (by transcript position) with *anchors* for those descendants. An anchor
is where the descendant renders inside its container's thread.

### 3.3 The graph record

```python
@dataclass(slots=True)
class ContextGraph:
    graph_version: int
    root_id: str                       # the prompt node
    focus_id: str | None               # the ACTIVE leaf of the active path (today's active topic)
    nodes: dict[str, ContextNode]
    edges: list[ContextEdge]           # semantic edges only; containment is container_id
    claims: dict[str, str]             # exchange first_info_id -> claiming node_id
    decisions: list[GraphDecision]     # generalized TopicDecision log, for replay
```

The **active path** is `root → … → focus`. Everything on it renders `expanded`;
siblings of path nodes render per the lens policy (§7).

---

## 4. Node kinds

### 4.1 Prompt node (`kind="prompt"`, id `prompt`, always the root)

Global, topic-independent context. Three parts, matching what ACE assembles today:

| Part | Content | Today's source |
| --- | --- | --- |
| `instructions` | working-area prompt, behavior guide, memory rules, tool instructions, instruction file, fallback prompt | `prompt:*`, `file:*`, `runtime:fallback_system_prompt` blocks |
| `tools` | the area-filtered `CanonicalToolDefinition` list — the **ceiling** of what any node may expose | `list_tool_definitions(area, memory_enabled)` |
| `custom` | global memory: behavior memory (behavior instruction), conversation-memory abstracts of other sessions, module blocks that are not topic-scoped | `memory:behavior`, `memory:conversation`, module context |

Each part is an ordered list of `PromptPart(kind, source, content)` — today's
`InstructionBlock` provenance is kept so `/debug.context.dump` still shows where every
byte came from. The prompt node is re-derived each inference, except parts already
marked "fixed at the session's first inference" (behavior and conversation memory),
which are snapshotted into the node payload so they stay byte-stable (D7).

Rule: **topic-related memory never goes here.** Memory goes to the prompt node only
when it is a behavior instruction or is global by class.

### 4.2 Topic node (`kind="topic"`)

Today's `TopicNode` becomes the payload: `segments`, `summary`, `completion`,
`origin`, `stats`, `usage_log`, `exclusion_note`. Status
`active | folded | archived`. Subtopics from subdivision are contained topics
(`container_id` = parent topic) — the structural `subtask_of` edges subdivision
creates today become containment.

Module-owned attachments live under `attachments.modules[owner]`. The default
memory module stores active-topic IDs, per-input notes and fold candidates
there. An inactive module's data remains opaque to the topic engine.

Topics carry no tool list: every node, `top_root` included, sees the area's tools
(§9 G6).

### 4.3 Subagent node (`kind="subagent"`, id = child `runtime_id`)

| Field | Source |
| --- | --- |
| title | delegation `task_name` |
| abstract | task description from the `start_subagent` arguments |
| status | `running | completed | yielded | failed | interrupted | lost` |
| result | parsed completion: `result`, `critical_steps`, `references`, `confidence`, yield summary |
| anchor | the `start_subagent` exchange in the container's thread |
| claimed | the acknowledgement result and the later completion `UPDATE` exchange |
| inner | the child `AgentRecord.context_graph`, by `runtime_id` |

Physically the child graph lives on the child's own `AgentRecord` (decided, G3: the
session file is already the unit of storage and sparse nesting is the house rule); logically it is
the node's subgraph, and `expanded` on a subagent node renders the child's
`summary`-level view of its own graph — never its full transcript into the parent.
Its container is the topic where it was started.

### 4.4 Job node (`kind="job"`, id = job `signature`)

| Field | Source |
| --- | --- |
| title | job name (G9) |
| abstract | the command, truncated |
| status | `running | completed | failed | cancelled | lost` |
| outcome | exit code, error, bounded stdout/stderr tail — **copied into the payload at completion** |
| anchor | the starting `shell` exchange with `mode="job"` |
| claimed | every `job_status`/`job_wait`/`job_read`/`job_cancel` exchange naming this signature, and the completion `UPDATE` exchange |
| inner | spool reference: path, manifest schema, supervisor/heartbeat data, notification owner, handoff history |

Folded (`summary`), the whole job — start, N polls, completion — projects as one
anchor: the original tool call with its result replaced by
`job <name>: <command> → <status>, exit <code>\n<tail>`. `expanded` shows the claimed
exchanges in place. Spool internals (signature, ids, heartbeats) are reachable only
through `context_expand` (§8), never in the default projection.

Foreground commands are ordinary exchanges, not job nodes.

### 4.5 Module node kinds

Modules register kinds as `module.<module_id>.<kind>` through `ModuleRegistrar`,
mirroring custom runtime kinds. A disabled module's nodes render `hidden` and are
preserved, never deleted, so re-enabling restores them.

---

## 5. Edges

```python
@dataclass(slots=True)
class ContextEdge:
    source: str
    target: str
    kind: str
    strength: float = 0.0
    signals: dict[str, float] = field(default_factory=dict)
    updated_at: str = ""
```

| Kind | Between | Render effect |
| --- | --- | --- |
| `contains` | any → any | implicit (`container_id`); nesting, order, fold scope |
| `subtask_of` | topic → topic | when the source is focused, the target's `summary` is shown |
| `relates_to` | any → any | raises the target's index rank; weighted and decayed as today |
| `blocked_by` | topic → topic/job/subagent | guidance line while the target is not finished |
| `depends_on` | topic → job/subagent | the target's outcome joins *recent results* when it completes while the source is folded |
| `references` | exchange-owning node → node | a later exchange in another container that touched the target (e.g. polling a job from a different topic) |
| `handed_off_to` | job → subagent/agent graph | records a `yield_control` handoff; crosses graphs (G5) |

---

## 6. Snapshot and projection

```python
@dataclass(frozen=True, slots=True)
class ContextSnapshot:                # replaced CanonicalInferenceContext (phase 2)
    origin: InferenceOrigin
    target: InferenceTarget
    prompt: tuple[PromptPart, ...]    # prompt node: `instructions` + `custom` parts
    tools: tuple[CanonicalToolDefinition, ...]  # tool ceiling
    path: tuple[SnapshotNode, ...]    # active path below the root; each node carries
                                      # its fold level and its exchanges' messages
    graph: tuple[PromptPart, ...]     # `graph` parts rendered from off-path nodes
    options: InferenceOptions

    @property
    def messages(self) -> tuple[CanonicalMessage, ...]: ...  # path, flattened
    def project(self) -> ProjectedRequest: ...  # (system_prompt, messages, tools)
```

Still to come with later phases: `turn_boundary_info_id` (D7, phase 4) and the
interleaving of a container's exchanges with its descendants' anchors (phases 3–5).

Projection, in order:

1. **System text** = prompt node `instructions` + `custom` (stable first), then the
   **graph index** (headline lines for indexed nodes), **recent results** (summary
   renders selected by `depends_on`/fold history), and **guidance** — the same
   placement topic blocks have today, so stable content still leads.
2. **Tools** = the prompt node's tool list (the agent area's tools).
3. **Messages** = depth-first walk of the active path. For each expanded node, its
   own exchanges in transcript order; at each descendant anchor, the descendant's
   rendering at its lens level. Exchange messages become `ModelMessage`s through the
   existing `project_message_content` origin tagging.
4. Validation: tool-call/result pairing holds, roles alternate as the adapter needs,
   no exchange appears twice. A failed validation falls back to the flat expanded
   path for that inference and records the defect — a projection bug may not fail a
   turn plain `AgentRuntime` would complete.

`build_provider_request_payload` and the live viewer keep working on the projection,
so "what the provider actually received" stays inspectable.

---

## 7. Lifecycle and lens policy

### 7.1 Who mutates the graph

| Event | Mutation | Writer |
| --- | --- | --- |
| message persisted | extend focused node's open segment | `SessionService._save_messages_locked` (as today) |
| stage-1 decision | topic create/fold/return/rollback/subdivide | `TopicService` → `GraphService` |
| `start_subagent` committed | create subagent node under focus, anchor = that exchange | delegation `after_append` path |
| subagent completion persisted | claim the update exchange, set result/status | parent result delivery |
| detached `shell` committed | create job node under focus | shell tool result commit |
| job tool / completion persisted | claim exchange; on completion copy outcome | `_save_messages_locked` (matches by signature) |
| `yield_control` handoff | `handed_off_to` edge; copy node into parent graph | subagent yield commit |
| recovery | generalized `repair_on_hydrate` | startup recovery |

All of these are read-modify-writes of the session record and go through one
primitive, `mutate_context_graph`, under the `SessionService` lock, re-validating
before save exactly like `mutate_topic_state`.

### 7.2 Fold horizon

An exchange is **foldable** only when it is sealed (all results committed) **and**
precedes `turn_boundary_info_id`. The current turn's exchanges always render
expanded, including a completion update that started a drain-only turn — the agent
must see what it is reacting to.

### 7.3 Lens policy

Per inference, the policy assigns a level to every node:

- active path → `expanded`;
- running subagent/job children of the path → `summary` (status changes visible);
- finished children of the path → `summary`;
- siblings and other topics → `headline` in the index, ranked by edges and stats;
- never by size: an over-limit context is compacted instead (§9 G11).

The lens is recomputed every iteration (so mid-turn completions update status lines
in the system text) but D7 forbids changing the level of a node whose rendering sits
in the message list before the turn boundary.

---

## 8. Tools

`topic_expand(topic_id)` generalizes to **`context_expand(node_id, part?)`**, routed
by node kind: a topic's thread, a subagent's critical steps or child summary, a job's
log tail via the spool. It answers in the tool result (pairing-safe, cache-safe)
rather than changing the lens. `topic_close` / `topic_return` stay topic-specific.
`recall_context` refs become node IDs (`<session_id>#<node_id>`), which conversation
memory already uses for topics.

---

## 9. Gaps and open questions

### Blocking design questions

- **G1 — Engine unification (D6). Resolved: unify.** `normal_engine` is the
  degenerate graph policy: one prompt node and one root topic that never folds, with
  job and subagent nodes beneath it. Every normal session therefore gains job and
  subagent folding; the engine choice only selects who creates and folds topics.
- **G2 — Old sessions. Resolved: drop.** The graph lands with a
  `SESSION_SCHEMA_VERSION` bump and no converter or compatibility reader. Sessions
  written under the old schema are ignored by the repository as unsupported and
  disappear from listings; their files are left on disk, not deleted. Release notes
  must say so.
- **G3 — Where subagent graphs live. Resolved: on the child record.** The child
  graph is stored on the child's own `AgentRecord.context_graph`; the subagent node
  references it by `runtime_id` and treats it as its inner subgraph logically. The
  subagent runtime reads only its own record, as today, and the parent never embeds
  a copy.

### Correctness gaps

- **G4 — Mixed exchanges. Resolved.** A claim names either a whole message or one
  tool call; the lens drops a claimed call together with its result and keeps the
  rest of the assistant message, dropping the message only when it is left with
  neither text nor calls. Call/result pairing therefore always holds.
- **G5 — Cross-container and cross-graph links.** A job started in topic A and polled
  in topic B; a subagent started in A that completes while B is focused; a job handed
  from a child graph to the parent. Proposed: the node stays in its origin container,
  the later exchange gets a `references` edge, and an arriving completion renders a
  short notice in the focused thread (the agent must react) while the result lands
  on the node. **Resolved as proposed:** a claim is folded only when its owner's
  anchor is in the same projected message list, so an exchange about a node
  rendered elsewhere stays in place; a poll or completion arriving while another
  topic is focused adds a `references` edge; a handed-over job completes in the
  parent as an anchorless job node and its completion is never folded.
- **G6 — Per-topic tool exposure.** Tools are an authority boundary (agent areas).
  A topic overlay may only *narrow* the area ceiling, and `RuntimeToolGateway` must
  reject a call outside the focused node's effective list, not just hide it. Open:
  who sets an overlay (classifier? user? area of the topic?), and whether history
  that calls a now-hidden tool is accepted by each adapter — verify against OpenAI
  Chat, Responses, and Anthropic before relying on it. Changing the tool list also
  breaks prompt-cache prefixes, so overlays should only change at turn tops (D7).
  **Resolved: no per-topic tool lists.** A normal session is the special case of
  one topic, so a per-topic list duplicated the area's tool list without a user;
  the overlay was removed. History may hold a call to a tool the request does not
  offer; the agent refuses any call outside the advertised list before it reaches
  the gateway.
- **G7 — Topic-related memory has no association today.** Memory items are global
  sliding queues with no topic key; key_info/experience/terms reach the model only by
  search. A topic's module attachment needs a retrieval trigger (on topic create/return,
  query with title+abstract through `memory_search`'s matcher), a staleness rule when
  the item is replaced or evicted, and a split of memory classes into global
  (behavior → prompt node) and topical (key_info, experience, terms → topic nodes).
  `conversation` stays global. **Resolved:** when a topic becomes ACTIVE the topic
  engine ranks `key_info`, `experience`, and `terms` items lexically against its
  title and abstract (no inference) and stores up to `topic_memory_max_items`
  references; the context engineer resolves them at render time as a
  `topic_memory` graph part, so an evicted item simply drops out.
- **G8 — Job outcome vs retention.** Retention may delete a finished job's spool. The
  node must copy its outcome (exit code, error, bounded tail) at completion, and
  `context_expand` must degrade to "logs removed" the way `recall_context` returns
  `context is removed`. **Resolved:** the completion copies status, error, and
  bounded stdout/stderr tails onto the node; `context_expand` answers from the node
  and points at `shell_job_read` for full logs. Exit codes are not in the completion
  notice, so `JobOutcome.exit_code` stays empty.
- **G9 — Job name.** The shell tool has no name argument. Add an optional `name` to
  `mode="job"` (cheap, model-supplied) or derive one from the command. Proposed: add
  the argument, fall back to the first command token. **Resolved:** optional `name`
  on `shell_command`; the fallback is the command's first line.
- **G10 — Subagent abnormal end.** `failed`/`interrupted`/`lost` subagent nodes need an
  end status, a parent notice, and inspectable inner context — the deferred
  diagnostics work. The node is the natural home; scope it into this work or keep it
  deferred. **Resolved in part:** `failed`/`yielded`/`interrupted` come from the
  completion and startup recovery's `Background work lost:` notice marks a node
  `lost`; `context_expand` on a subagent node shows the outcome, the child's jobs,
  and its last reply. Richer abnormal-end diagnostics remain deferred.

### Engineering gaps

- **G11 — Size limit and compaction.** The lens
  folds by the fold horizon only and never by size. `core.context` sets a limit
  (`limit_tokens`, else `limit_ratio` of the model's window);
  `runtime/context_compaction.py` estimates the projected request at chars/4,
  calibrated by the last provider-reported size, before every model call. Over the
  limit a linear conversation is compacted automatically into the agent's durable
  `CompactionNode` (shortened old tool results, then a running summary of the oldest
  turns; see `docs/aiix.md`). The topic engine runs the same compaction over only the
  expanded conversation, the ACTIVE topic's thread, into that topic's own node;
  folded topics are never compacted. The graph skim trims rendered topic blocks
  to the remaining budget and persists its cuts for each matching block.
  `/compact` runs the same pipeline on request.
- **G12 — Module context contract.** `ModuleContextRequest` passes flat `messages`
  and returns blocks. It must receive a read-only graph view and return either prompt
  `custom` parts or nodes of its registered kinds. **Open:** modules return
  `PromptPart`s (filed as `custom`) and may register node classes, but receive no
  graph view. **Decided:** the graph stays invisible to modules for now.
- **G13 — Consumers of the old record.** `inference_context.py` dumps,
  `/debug.context.show`, `aiix_test/mock_agent.py` (`_resolve_actor` reads the
  context), `topic_replay.py`, and every gateway `complete_context` signature move to
  `ContextSnapshot`. `ReplayProducer` is unaffected (it records only inputs and final
  responses). **Resolved** in phase 2.
- **G14 — Edge budget. Decided; open.** `relates_to` scoring and decay exist for
  topics only. Decided: a score is a basic property of every node (`docs/todos.md`).
- **G15 — Subdivision nesting. Open.** Subdivided children are still flat topics
  under the prompt root, linked by structural `subtask_of` edges, rather than
  contained by their parent. Topic expansion and archival read those structural
  edges, so moving to containment is a topic-behavior change of its own. Decided:
  nest them; a subgraph is folded unless ACTIVE or expanded, and a subagent node
  links its child's graph as its subgraph (`docs/todos.md`).

### Possible later node kinds (not in scope)

Internet artifacts (`web_*`, already ID'd and manifest-classified) and foreground
commands with very large output are natural `artifact` nodes using the same
claim/anchor mechanism.

---

## 10. Implementation phases

1. **Records** — `domain/context_graph.py` (node, edge, graph, kind registry,
   validation), node kinds wrapping today's topic payload. Tests: round-trip,
   containment-tree and claim validation.
2. **Projection parity** — *done.* Normal-engine and subagent provider payloads
   are byte-identical to the old pipeline on all three adapters. One deliberate
   change: topic `graph` parts now follow every prompt part instead of sitting
   between the instruction file and conversation memory, so the stable prefix is
   not invalidated when the topic graph changes (D7). ACE, gateways
   (`projected_gateway_inputs`), dumps, the live viewer, modules (`PromptPart`), and
   the mock agent use `ContextSnapshot`; `CanonicalInferenceContext` and
   `InstructionBlock` are deleted. `TopicContextFrame` stays, now carrying `graph`
   parts and the active topic's title, until phase 3 replaces it with node
   renderers. Normal sessions and subagents run in the single `top_root` path node.
3. **Topic migration** — *done.* `SessionRecord.topics` became the main agent's
   `AgentRecord.context_graph` (session schema 12, no converter: schema-11 sessions
   are ignored, G2). Node kinds are typed subclasses of `ContextNode` (`PromptNode`,
   `TopicNode`, `SubagentNode`, `JobNode`, and `ModuleNode` for an unregistered
   module kind) rather than a generic payload field; the JSON keeps kind fields under
   `payload`. `TopicState`, the old `TopicNode`, and `TopicEdge` are deleted;
   `TopicService` runs directly on `ContextGraph` through
   `SessionService.mutate_context_graph`, which validates the graph against the
   agent's transcript before every save. `topic_expand(topic_id)` is now
   `context_expand(node_id)`, which rejects non-topic nodes until their phases land.
   Replay artifacts carry `context_graph` instead of `topics`. Deliberately *not* in
   this phase, so topic behavior is unchanged: subdivision still records children as
   flat topics under the prompt root with structural `subtask_of` edges (nesting them
   by containment would put the folded parent on the active path), and normal
   sessions are not seeded with a persisted `top_root` — both move to phase 4, where
   job nodes first need a graph on every agent.
4. **Job nodes** — *done.* Every agent now has a graph: normal-engine main agents
   and subagents are seeded with `top_root` (origin `root`) at creation; topic
   sessions seed their own first topic. `domain/context_indexer.py` runs inside
   `SessionService._save_messages_locked` and turns a committed `shell_command`
   `mode="job"` call into a `JobNode` (id = signature, anchor = that call), claims
   `shell_job_*` calls, the start notice, and the completion, and copies the outcome
   (G8). An indexing failure restores the graph and never fails the save.
   `runtime/context_lens.py` folds claimed exchanges into the anchor's rewritten tool
   result, within the fold horizon (D7): the agent loop passes the current turn's
   first message, and the anchor shows only what was known before it. Claims and
   anchors may name a tool call, validated through `tool_call_message_ids`.
   `topic_close`/`topic_return` refuse outside a topic-engine main agent so
   `top_root` never folds; `context_expand` reads the calling agent's own graph.
5. **Subagent nodes** — *done.* A committed `start_subagent` creates a
   `SubagentNode` keyed by the child runtime id; the `Subagent completion:` update
   (or recovery's `Background work lost:`) sets its status and outcome. A child's
   `yield_control` handoff records `handed_off_to` edges in the child graph, and the
   handed job completes in the parent as an anchorless node (G5, G10).
6. **Topic attachments** — *done.* Topic memory references (G7) and refusal of
   unadvertised calls (G6), described in §9. Tool overlays were later removed.
7. **Docs and viewer** — *done.* `docs/aiix.md`, the glossary, and `AGENTS.md` are
   current. Each snapshot carries a `GraphView` (every node's fold level, edges, the
   folded ids, the turn boundary) that dumps include and the live viewer draws as
   an SVG per agent: containment tree, kind colors, fold-level borders, the focus
   ring, semantic edges, cross-graph stubs, a node inspector, and anchor badges in
   the conversation.
