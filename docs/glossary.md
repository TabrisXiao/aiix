# AIIX Glossary

Shared vocabulary for people and agents working in this repository. Each entry is a
short definition plus where the term lives; `docs/aiix.md` holds the full
architecture. Use these words with exactly these meanings in code, docs, and chat,
and add an entry here when you introduce a new one.

## Conversation and time

| Term | Meaning |
| --- | --- |
| **Round** | The user-facing interval from one user input until the agent has finished replying and is waiting for the next input. It can span several turns, e.g. a delegation that yields and resumes when the subagent reports back. The status bar's `round ~$…` figure and the `last_round_tokens` / `last_round_estimated_cost_usd` fields of `conversation_status` measure a round (`runtime/agent.py`, `_update_conversation_status`). |
| **Turn** (turn operation) | One admitted agent operation: a single `AgentRuntime` run of the model/tool loop, carried by `AgentTurnPayload` and identified by its `turn_signature`. It ends `completed`, `yielded`, `iteration_limit`, `interrupted`, or `failed`; `last_turn_status` records the latest turn's outcome. Code names such as `AgentTurnExecutor`, `turn_observer`, and "turn top" use this meaning. |
| **Drain-only turn** | A turn started with no new user message because the agent's inbox had queued updates (a subagent result, a job completion). Status-only updates are persisted without a model call; inference-worthy ones resume reasoning. It continues the current round. |
| **Turn top** | The start of a turn, before the user input is persisted. One of the two points where a topic transition may happen. |
| **Iteration** | One pass of the model/tool loop inside a turn: one model call plus any tool calls it requests. Bounded by `max_iterations`. |
| **Iteration limit** | A turn reaching `max_iterations`. Never a failure: the turn builds an `IterationLimitReport` (recent calls, repeated identical calls, failure streak, latest note, `looks_stuck` hint). A stuck subagent stops as `iteration_limit`; otherwise the agent runs a self-check (`runtime/iteration_limit.py`). |
| **Self-check** | The one extra inference at the iteration limit, offering only `request_more_iterations`. The agent finishes now or asks for more budget; the user approves (the same turn continues with the cap added) or rejects (the turn ends as `iteration_limit`). |
| **Safe checkpoint** | A point in the loop where queued instructions may be applied (before inference, after inference, at a yield). |
| **Mid-turn input / instruction** | A user message sent while a turn is active. It is queued as `SESSION_INPUT` and applied at the next safe checkpoint; a model response that did not see it is discarded as **stale**. |
| **Yield / yielded** | A turn ending to hand control back without a final answer: the main agent after starting detached work, or a subagent via `yield_control`. `yielded` is not failure. |

## Sessions and agents

| Term | Meaning |
| --- | --- |
| **Workspace** | The data root (`$AIIX_HOME` or `~/.aiix`) holding `config.json`, sessions, runtime records, memory, and modules. Each session also has one file/tool workspace directory. |
| **Session** | One self-contained `session.json` with its agents, transcripts, metadata, and temp artifacts. |
| **Main agent** | The session's primary agent, identified by `main_runtime_id`. Delegates commands via `start_subagent`, manages jobs and can use enabled memory tools. |
| **Subagent / child** | A one-shot agent created per delegation, with its own `AgentRecord` and transcript in the same session. Never replayed after a crash. |
| **Parent** | The agent that delegated to a subagent and receives its compact completion. |
| **Agent area** | The working area (`software_engineering`, `code_review`, `internet_researcher`, …) that selects the area prompt and allowed tool groups (`config/agent_areas.json`). Chosen by triage for main agents. |
| **Engine** | The `AgentRuntime` implementation a session uses (`agent.engine`, fixed at creation): `normal_engine` or `topic_context_engine`. Not a runtime kind. |
| **Library (xlibrary)** | The optional `xlibrary` module's store of the user's own documents: one per workspace, versioned documents keyed by `doc_id` at a logical path, with `meta.json` as the authority (`src/modules/xlibrary/`). |
| **Librarian** | An agent of the xlibrary module's subagent-only `xlibrary` area: the only agent that can change the library. Main agents delegate every library task to it. |
| **Desk** | A librarian's private scratch folder, `module_data/xlibrary/desk/<runtime_id>/`, used as its agent workspace. It is removed when the librarian ends, unless jobs it yielded to the parent still run. Nothing on it is in the library until imported. |
| **Embedder** | The pluggable xlibrary provider that turns text into vectors for semantic search: an object with `model_id` and `embed(texts)`, registered in the `aiix.xlibrary.embedders` entry-point group. None ships with aiix; without one, library search is lexical. |
| **Library archive** | A verified `.xlib` zip of an xlibrary library, or one branch of it, made by `aiix-xlibrary export` and loaded back by `aiix-xlibrary import` (`restore` into an empty library, or `merge`). It carries documents, their text, and library memory, never the lease, desks, staging, or derived caches. Not the same as the readable zip bundle of `xlibrary_export`. |
| **Library memory** | The xlibrary library's own memory (`memory.json` in the library root): `conventions`, `preferences`, and `lessons` queues that only the librarian writes and every later librarian sees. Separate from user memory. |
| **Rendition** | A derived format of one library document version, such as the PDF of a markdown resume. It is stored beside that version, not as a new version. |
| **Module area** | An agent area contributed by a feature module (`ModuleRegistrar.add_agent_area`). It lists core and `module.<id>*` tool groups, and as a subagent-only area it may give each agent its own workspace (for example the xlibrary librarian's *desk*), an end hook, and shell guards. |
| **Triage** | The first-message classification that picks the session title and agent area. |
| **Transcript** | An agent's ordered, append-only `MessageRecord` list. |
| **Conversation status** | Usage/cost summary in an agent's `metadata.conversation_status`: session totals (`total_*`), the latest round's tokens and cost, and the latest turn's status. Estimates come from response usage times the bundled price tables, not from provider billing. |

## Communication

| Term | Meaning |
| --- | --- |
| **PortPackage** | The only addressed envelope, `{data_type, data}`, for both frontend/backend and runtime work traffic. |
| **PortDataType** | The receiver's public nested enum; its member chosen as `data_type` selects the receiver's handler. |
| **Signature** | A request's correlation ID. One package-level `signature` ties a frontend request's handshake, progress, and single final result; a detached shell job's signature is also its durable identity. |
| **Admission** | A port send being accepted into the target's mailbox. Admission is not completion. |
| **Handshake** | `signal.accepted`, the non-final package opening a request lifecycle. |
| **`update` / `close`** | Stages of a runtime `UPDATE` report: `update` is partial, only `close` ends the request. |
| **Emergency plane** | The inbound queue for stop/cancel/terminate, read before ordinary input. |
| **Inbox** | A frontend's own `InterfaceInbox`, drained by its single renderer consumer. |
| **Conduit** | A `RuntimeConduit` bound to one runtime ID, used to address other runtimes. |
| **`request.*` / `signal.*` / `info.*` / `stream.chunk`** | Inbound commands / handshakes and progress / discrete results / incremental tool output. |

## Runtimes and work

| Term | Meaning |
| --- | --- |
| **Runtime** | A `RuntimeObject` wrapper hosting one module (agent, shell execution, internet access, memory, subagent, or a module kind). Status is exactly `idle`, `active`, `error`, or `lost`. |
| **Runtime kind** | `agent`, `shell_execution`, `internet_access`, `subagent`, or `module.<id>.<kind>`. |
| **Shared runtime** | One per orchestrator and shared by all sessions: shell execution, internet access, memory. |
| **Operation** | One unit of work inside a runtime, keyed by `(source_runtime_id, signature)`. |
| **Lease** | Scheduler permission that must be held before a runtime, operation, or job is published. |
| **End reason** | `terminated` or `finished`, kept beside `lost` so projections can say why a runtime ended. |
| **Foreground command** | A shell command whose tool call blocks until it finishes. |
| **Detached job** | A `mode="job"` shell command owned by `ShellJobManager`, not a runtime. It survives normal shutdown. |
| **Spool** | A job's directory, `sessions/<session_id>/temp/<signature>/`, with manifest, logs, and result. |
| **Handoff** | A subagent's `yield_control` redirecting named job completions to its parent. |
| **Tool inversion** | Agents advertise tools but execute them only through the orchestrator-owned runtime selected by the tool definition. |
| **Recovery** | Startup reclassification of old runtime records before any runtime is admitted, plus the user-approved recovery of shell jobs an earlier run left unfinished. Both read only the monitor list. |
| **Monitor list** | The `<workspace>/monitor/` folder: one entry per nonterminal runtime record and per shell job AIIX still owes something (unfinished, or finished with an undelivered notice). Startup reads only these entries. |
| **Open session** | A session a frontend created or resumed in this process. Only open sessions receive job completion notices; others keep them until opened. |
| **Retention** | Background deletion of terminal records and inactive classified artifacts only. |

## Context, models, and memory

| Term | Meaning |
| --- | --- |
| **Context snapshot** | `ContextSnapshot` (`aiix/domain/context_snapshot.py`): the frozen, provider-neutral view of one inference built by `AgenticContextEngineer` — prompt parts, tools, the active path with its messages, graph parts, target. |
| **Projection** | `ContextSnapshot.project()`: the single lowering of a snapshot into the linear request adapters translate (system text, messages, tools). |
| **AIIX guide** | AIIX's own two-level user guide for the main agent (`aiix/config/guide/`): `index.md` is a table of topic ids with one-line scopes, and each `<topic>.md` holds that topic's details. Loaded only on demand through the read-only `aiix_guide` tool (no topic returns the index); never part of the prompt. |
| **Prompt part** | `PromptPart`: one ordered piece of system text with kind, source, and section (`instructions`, `custom`, or `graph`). |
| **Adapter** | A provider translation layer: `openai_chat_completion`, `openai_response`, or `anthropic`. |
| **Realized context** | The prompt a provider actually received for one model call, after the adapter translated the context snapshot. Its size is the provider-reported prompt tokens (`context_tokens`), not a local count. |
| **Context window** | A model's total context limit in tokens, from `core.models.<model>.context_window`. It sizes the `ctx` display and the ratio-based compaction limit. |
| **Usage snapshot** | Normalized token counts and estimated cost for one model call (`UsageSnapshot`). |
| **Estimated cost** | Local cost computed from response usage and the bundled price tables; it covers only this agent's own calls. Shown as `round ~$…` / `session ~$…`. |
| **Organization cost** | Billed spend for the whole provider organization (every key, project, and user) for one UTC day, read from the provider's admin cost API by `OrgCostService`. Shown by `/cost.today`; never mixed with estimated cost. |
| **Admin key** | A provider organization admin credential (`openai_admin_api_key`, `claude_admin_api_key`), used only to read organization cost. A regular API key cannot read cost. |
| **Context graph** | `ContextGraph` (`aiix/domain/context_graph.py`): one agent's typed node/edge index of its context. Nodes reference content (transcript spans, child records, job spools) and never copy it. Its per-inference view is the context snapshot; design in `docs/context-graph-design.md`. |
| **Context node** | One graph node: a `kind` (`prompt`, `topic`, `subagent`, `job`, or `module.<id>.<kind>`), title, abstract, status, one `container_id`, a kind-typed payload, and attachments. Ids are reused: `prompt`, `top_N`, the child `runtime_id`, the job `signature`. |
| **Containment / container** | The tree formed by each node's single `container_id`, rooted at the prompt node. It alone decides nesting (subgraphs), order, and fold scope; semantic edges never do. |
| **Exchange** | The smallest unit a node can claim or fold: one non-tool message, or one assistant message with all its tool results. |
| **Anchor / claim** | A job or subagent node's *anchor* is the exchange that started it, where it renders in its container's thread; its *claims* are the later exchanges (polls, completions) folded into it. |
| **Fold horizon** | The current turn's first message. Only exchanges before it fold, and a folded anchor reports only what was known before it, so a turn's earlier context stays byte-stable. |
| **Root topic (`top_root`)** | The single never-folding topic every `normal_engine` main agent and every subagent runs in: the degenerate graph policy. |
| **Topic memory** | Memory items attached to a topic when it becomes ACTIVE, rendered as a `topic_memory` graph part. |
| **Context size limit / compaction** | The `core.context` cap on one inference's estimated size. Compaction shortens old tool results and replaces the oldest turns with a running summary. One `CompactionNode` per scope (the transcript or one topic's thread) records the cuts. It runs automatically over the limit or on request with `/compact`. In topic sessions it compacts the ACTIVE topic's thread. Its *graph skim* shortens the rendered topic results, index, memory and guidance to fit the remaining budget. |
| **Fold level** | How a node renders at one inference: `hidden`, `headline`, `summary`, or `expanded`. The per-inference assignment of levels is the *lens*. |
| **Topic / segment** | In topic mode, a topic is a `TopicNode` in the main agent's context graph: an ordered view over transcript segments; exactly one is ACTIVE (the graph's *focus*). Topics never own messages. Retrieved with `context_expand(node_id)`. |
| **Focus** | The context graph's ACTIVE leaf (`focus_id`): today the ACTIVE topic. The active path runs from the prompt root to it. |
| **Fold** | Closing a topic into a summary when the conversation pivots away; lossless. |
| **Stage 1** | Topic classification at a turn top: CONTINUE, PIVOT, RETURN, or ROLLBACK. |
| **Memory classes** | `conversation`, `experience`, `key_info`, `terms`, `behavior`, `system`: fixed-capacity queues in the shared memory file. A full searchable class removes its least important item; `behavior` and `conversation` drop their oldest. |
| **Importance (memory)** | `max(-1 x days since recalled, -0.5 x days since added)` for an item of a searchable class: never positive, higher is more important. Orders relevant search results and chooses what leaves a full class. |
| **Memory operation** | An `add`, `update` or `drop` named by the agent that learned something; `update` and `drop` give the ID of an item that agent was shown. |
| **Memory module** | An optional feature module selected through `add_memory_module`. The official `memory` module is enabled by default. |
| **Subagent type** | A subagent-only working area with a role prompt, tool restrictions and iteration budget. |
| **Tool guidance** | A prompt fragment referenced by a tool and included once when advertised to a child. |
| **System lesson** | An observation tied to a particular host and shell environment. |
| **Task-matched memory** | Eligible records selected from a delegated task and hints before the child's first inference. |
| **Reply section** | A named part of a completed child report, optionally requested by the memory module. |
| **Memory index** | Search metadata stored with a record, including aliases, keywords and a paraphrase. |
| **Automatic recall** | Retrieval applied to a human input at ingestion, with any resulting note scoped to that input. |
| **Write lease (memory)** | Exclusive lock on the memory file; without it a process is read-only. |
| **Output formatting layer** | The display-only pipeline (`aiix_interface/output_format.py`) every frontend runs agent-authored text through before drawing it, e.g. folding characters the console font cannot draw to ASCII. Stored text is never changed. |
| **Module** | An optional feature package registering tools, context, units, and runtimes through `ModuleRegistrar`. |
| **Replay** | Running a recorded session deterministically against the mock agent (`aiix --replay`). |
