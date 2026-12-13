# AIIX Repository Guide

This guide is a concise routing map for work in this repository. The current
code-derived architecture is documented in `docs/aiix.md`; read the relevant source
and tests before relying on older planning notes.

## Project overview

AIIX is a Python 3.14+ local AI agent assistant. The CLI and Textual TUI are thin
frontends over one in-process backend. The backend owns workspace composition,
sessions, model inference, tools, runtime lifecycle, recovery, storage, and resource
admission.

Top-level packages:

- `src/aiix/`: backend domain, orchestration, runtime, providers, tools, storage,
  security, configuration, and composition;
- `src/aiix_interface/`: shared frontend input protocol, commands, gateway client,
  correlation, workspace config, secret-vault integration, and session replay;
- `src/aiix_cli/`: plain terminal frontend;
- `src/aiix_tui/`: Textual frontend. The output panel is an interchangeable view
  (`views/`), selected by the session's engine; `BaseView` is the default.
- `src/modules/`: optional official feature modules. Each module uses the folder name
  as its ID and exports `module.py:create_module`; official modules have no manifest.
- `src/aiix_test/`: deterministic mock-agent gateway, session-to-replay producer,
  and replay runner. Checked-in replay cases live in `tests/replays/`; the runtime
  package avoids the name `test` because that is Python's standard-library suite.
  `aiix --replay <path>` runs a case automatically in an isolated, read-only TUI
  replay session.

## Start every task here

1. Run `git status --short`. Preserve unrelated user changes and untracked scratch
   files.
2. Read `docs/aiix.md` for the implemented architecture, then inspect only the source
   and tests relevant to the task. Use the terms in `docs/glossary.md` with their
   defined meanings (notably *round* vs *turn*), and add any new term there.
3. Trace cross-cutting composition from `src/aiix/bootstrap.py` and dispatch from
   `src/aiix/orchestration/orchestrator.py`.
4. Reuse existing typed contracts, runtime wrappers, ports, repositories, and
   canonical inference records. Do not introduce a parallel route or data model.
5. Run focused executable test scripts while iterating. Run the full regression pass
   for cross-layer changes.
6. If the change adds or alters anything a user would notice (a setting, command,
   launch flag, tool, module, or capability), read
   `src/aiix/config/guide/guide-maintenance.md` before you finish and update the AIIX
   guide as it describes. The in-app agent learns what AIIX can do only from that
   guide, so a feature missing from it does not exist for the agent. The task is not
   done until `python scripts/test_aiix_guide.py` passes.

## Current execution path

```text
CLI/TUI
  -> aiix_interface.InterfaceProtocol
  -> aiix_interface.GatewayClient
  -> addressed port to Orchestrator
  -> inbound EventBus (emergency before ordinary input)
  -> Orchestrator
  -> RuntimeObject operation
  -> AgentRuntime / ShellExecutionRuntime / InternetAccessRuntime / MemoryRuntime / subagent
  -> Orchestrator package publisher
  -> addressed frontend port
  -> that frontend's InterfaceInbox
  -> one renderer consumer
```

Important communication distinctions:

- `PortPackage` is the sole addressed envelope for frontend/backend traffic and
  ordinary runtime work. Its shape is `{data_type, data}`.
- `data_type` is a member of the target receiver class's public nested `PortDataType`
  enum; it selects the receiver's handler.
- Frontend workflow packages keep their frozen typed payload and correlation fields
  inside `data`; there is no `Event`/`EventType` wrapper.
- Frontend lifecycle correlation uses one package-level `signature`; there is no
  package-level `request_id` or `turn_signature`. `session_id` is optional for
  pre-session traffic. Target, parent, and child operation signatures belong in
  typed payloads.
- `EventBus` is inbound-only; despite its historical name, it queues
  `PortPackage` objects on ordinary and emergency planes.
- `Port`/`RuntimeConduit` carries addressed packages between participants.
- `RuntimeRouter` handles runtime status, cancellation, and signed result delivery;
  it is not the ordinary work-delivery path.
- Each frontend owns its own `InterfaceInbox`; there is no shared outbound queue.

## Runtime ownership

| Kind | Ownership | Lifetime |
| --- | --- | --- |
| `agent` | One per active session | Persistent session host; one operation at a time |
| `shell_execution` | One `ShellExecutionRuntime` per orchestrator, shared by all sessions | Persistent tool host and manager for every shell job |
| `internet_access` | One `InternetAccessRuntime` per orchestrator, shared by all sessions | Persistent, parallel, security-bounded internet host |
| `module.<id>.memory` | One shared `MemoryRuntime` if the active memory module has tools | Main agents only, with module-owned storage and lifecycle |
| `subagent` | Fresh child per delegation | One-shot; never replayed after a crash |

Shell jobs are not runtimes. `ShellJobManager` inside `ShellExecutionRuntime` owns
all active jobs. A job's originating `signature` is its durable identity and spool
directory name; `session_id` is ownership/routing metadata only.

`RuntimeObject` owns worker threads, cancellation, bounded instructions, transient
requests, operation artifacts, and lifecycle transitions. `RuntimeRegistry` owns the
live index and runtime creation. `RuntimeScheduler` must grant a lease before a
runtime record, worker, or operation artifact is published.

## Architectural invariants

- The orchestrator is the only routing and runtime-creation authority.
- Optional modules contribute tools, context, lifecycle units, task-flow sources,
  custom runtimes, and agent areas through `ModuleRegistrar`. Their custom runtime
  kinds use `module.<module_id>.<kind>` and are wrapped/admitted by the
  orchestrator-owned registry; disabled modules are not imported. A module tool's
  group is `local` or its own `module.<module_id>[.<name>]`; the orchestrator
  re-checks the sender's persisted area for every non-`local` tool. A subagent-only
  module area may give its agents a workspace inside the module data directory
  (the child record's sparse `workspace`), an end hook, and shell guards; module
  areas can never opt into `internet`.
- Frontends and runtimes communicate only through addressed `PortPackage` objects;
  do not add a parallel envelope or direct cross-runtime object calls.
- A port send reports mailbox admission, not work completion.
- Capacity-managed shared runtimes drain one mailbox item at a time; retryable
  scheduler refusal must not discard later admitted packages.
- Each runtime owns the transient request graph for work it is waiting on. Do not add
  a global waiter registry.
- A runtime status describes executor lifecycle and is exactly `idle`, `active`,
  `error`, or `lost`. Work success/failure travels in a final signed response. The
  record's `end_reason` (`terminated`/`finished`) only lets orchestrator projections
  and the `request.orchestrator.status` summary say why a runtime is `lost`.
  Backend units (`AiixUnit`) have a start/stop lifecycle but no health status.
- TUI exit sends `request.orchestrator.terminate`; shutdown cancels and joins every
  runtime wrapper and releases registry notifier/subscriber state.
- Agent runtimes advertise area-filtered tool definitions and execute tools only
  through the definition-selected orchestrator-owned shared runtime.
- Only the subagent-only `internet_researcher` area has `web_search`, `web_fetch`, and
  `artifact_read`; it has no shell, patch, delegation, or module-mutation tools.
- Enable zero or one memory module. The official `memory` module is the default.
  Only main agents use its tools. Core checks session permissions and requires
  approval for the first read from each earlier conversation. The module owns
  its write lease, local search, automatic recall, child snapshots and background
  filing of lessons from successful final reports. The reporting agent names each
  change (`add`, or `update` / `drop` of an ID it was shown); only `add` is
  searched for an existing item first. Internet workers are excluded.
- Shell start/status/wait/read/cancel are tool operations inside that same runtime;
  do not create a job runtime, job port, self-addressed package, or runtime record.
- Frontends render `signal.tool.completed` as shell success only for foreground
  commands. Detached commands use `signal.shell_job.started` and
  `signal.shell_job.completed` lines keyed by the job signature; keep the normal
  `terminal>` prefix color and color only their status text orange.
- The main agent delegates every shell command and retains job tools and
  `start_subagent`. Only `coder` can patch. The `operator` runs commands.
  `code_reviewer` and `explorer` have an inspection guard. Local children have the explicit
  `yield_control` lifecycle tool, but no recursive delegation. Starting a detached
  job never implicitly yields a subagent: its completion targets the child until that
  tool durably hands selected jobs to the parent. `yielded` is not failure.
- Reaching `max_iterations` is never a failure (`runtime/iteration_limit.py`). A
  subagent whose evidence looks stuck stops at once as `iteration_limit`, and the
  main agent takes over. Otherwise the agent gets one self-check inference that
  offers only `request_more_iterations`. That tool is always user-confirmed and is
  never advertised in ordinary inferences. Approval adds the cap and the same turn
  continues, with no limit on asks; rejection ends the turn as `iteration_limit`.
  The parent main agent is not asked in between.
- A second message during an active agent turn is queued as a safe-checkpoint
  instruction. A stale model response that omitted it is discarded.
- Runtime `UPDATE` data types explicitly state `stage=update|close`; only `close`
  ends a request.
- Sessions own one workspace plus durable agent records and transcripts. Nested
  agent JSON is sparse: runtime identity comes from the map key, main identity from
  `main_runtime_id`, and adapter/credential selectors are derived from `model` when
  loaded. Runtime records contain only lifecycle identity and status.
- Each session is one self-contained JSON file. Hold the `SessionService` lock across
  every session read-modify-write.
- A session names one `agent.engine`, fixed at creation. `topic_context_engine`
  selects the `TopicAgentRuntime` *engine* for the same `agent` runtime kind; it
  never adds a runtime kind, a port data type, or a parallel route. Per-engine
  settings live under `core.engine.<engine name>`, never in the session record. Topics own ordered views over
  the existing transcript, never the messages; exactly one is ACTIVE and holds the
  only open segment; transitions happen at turn tops or committed tool boundaries;
  and a classifier or summarizer failure degrades to CONTINUE rather than failing a
  turn plain `AgentRuntime` would complete.
- Every agent owns a context graph (`AgentRecord.context_graph`): a topic session's
  main agent its topics, every other agent one never-folding `top_root`. Job and
  subagent nodes are indexed in the message save and fold into their anchor only
  before the current turn's first message; a claimed tool call always leaves with its
  result. Indexing never fails a save, and `topic_close`/`topic_return` never fold
  `top_root`. Topics carry no tool list; the agent refuses any call to a tool the
  inference did not advertise. Over the `core.context` size limit the only remedy
  is compaction, never folding by size. Compaction runs automatically as a stage
  pipeline into a durable `CompactionNode` per scope (the transcript, or one
  topic's thread); the transcript is never changed. Both engines run the same
  `ConversationHistoryStage` over only the conversation the context expands (the
  topic engine: the ACTIVE topic's thread, never folded topics); the topic engine's
  graph-skim stage then trims rendered topic blocks to fit, recording cuts for
  those exact blocks in the topic's compaction node. `/compact` (`request.run.compact`) runs a
  forced compaction as an agent-runtime operation between turns.
- Persistence goes through repository protocols. Keep filesystem-specific behavior
  in the filesystem adapter or shell spool.
- Provider-neutral runtime code uses `ContextSnapshot` (lowered only by its
  `project()`); provider-specific
  translation stays in model gateway adapters.
- The frontend may persist secrets in an OS vault. The backend stores raw provider
  credentials only in `InMemorySecretStore`; do not write or emit them.
- Startup recovery runs before runtime admission and reads only the monitor list
  (`<workspace>/monitor/`, one entry per unfinished runtime record or owed shell
  job), never the records or spools. Stable agent hosts are recreated and unfinished
  subagents are marked lost without replay. Shell jobs an earlier run left unfinished
  are recovered or discarded only on the user's answer (`request.shell_jobs.recover`);
  job completion notices reach only sessions a frontend created or resumed in this
  process, and expire after `core.shell.notice_expiry_days`.
- Retention may delete only terminal records and manifest-classified inactive
  artifacts in flat session or workspace temp roots. Live work and pending
  completion notifications are protected.
- Refactors use hard cutovers. Update in-repository callers and tests together, then
  remove the superseded route/schema/name.

## Source routing

| Change | Read first | Usually verify/change |
| --- | --- | --- |
| Composition or lifecycle | `src/aiix/bootstrap.py` | `unit.py`, workspace init in `orchestrator.py` |
| Frontend workflow package contract | `orchestration/ports.py`, `orchestration/event_contract.py` | `gateway_client.py`, orchestrator handler, `event_sink.py`, renderer/filtering |
| Ports or addressing | `orchestration/ports.py` | `orchestrator.py`, `runtime_object.py`, `test_ports.py` |
| Runtime lifecycle/control | `runtime/runtime_object.py` | registry, router, scheduler, frontend runtime commands |
| Runtime request/update semantics | `runtime/runtime_request.py` | agent instruction handling, shell/subagent result reporting, router |
| Sessions/messages/recovery metadata | `orchestration/session_service.py` | `domain/models.py`, storage adapter, replay paths |
| Agent loop/tool inversion | `runtime/agent.py` | `agent_turn.py`, `tool_gateway.py`, shared shell execution |
| AIIX guide (agent-facing self-description) | `src/aiix/config/guide/index.md`, `runtime/guide_tool.py` | the topic page for the changed feature, `prompts/tools/main_agent.md`, `test_aiix_guide.py` |
| Context snapshot/memory | `runtime/agentic_context_engineering.py` | `domain/context_snapshot.py`, `domain/context_graph.py`, `domain/inference.py`, `modules/contracts.py`, prompt assets/areas |
| Context size limit/compaction | `runtime/context_compaction.py` | `config/context_settings.py`, `core.context` in `default_config.json`, `CompactionNode` in `domain/context_graph.py`, `prepare_context`, `_compact_context`/`_compaction_scope`/`_compaction_stages`/`compact_now` in `agent.py` and `topic_agent.py`, `/compact` (`RUN_COMPACT` in `ports.py`, `_handle_run_compact`, `AgentTurnExecutor._compact`), `internal/compaction_*.md` prompts |
| Context graph (jobs, subagents, folding) | `domain/context_graph.py`, `docs/aiix.md` | `domain/context_indexer.py` (save-time indexing), `runtime/context_lens.py` (folding), `topic_tools.py` (`context_expand`), viewer `viewers/context.html` |
| Provider or model routing | `runtime/model_gateway.py` | `anthropic_gateway.py`, `config/models.py`, provider tests |
| Delegation | `runtime/delegate_tool.py` | `subagent.py`, agent areas, isolation/lifecycle tests |
| Iteration limit | `runtime/iteration_limit.py` | self-check in the `agent.py` loop, `iteration_limit` result in `subagent.py`, `test_iteration_limit.py` |
| Shell and durable jobs | `runtime/shell_execution.py` | job store/runner, shell tool, recovery and job tests |
| Internet access | `runtime/internet_access.py` | runtime modules, tool routing, agent areas, retention, privacy/security tests |
| Memory | `docs/memory.md`, `src/modules/memory/module.py`, `aiix/modules/contracts.py` | `store.py`, `tools.py`, `conversation.py`, `search.py`, `aiix/modules/memory_access.py`, orchestrator routing, ACE, memory tests |
| Retention | `runtime/runtime_retention.py` | registry protection APIs, retention tests |
| Shared input/commands | `aiix_interface/protocol.py` | `commands.py`, `gateway_client.py`, CLI/TUI handling |
| Live context, memory, and library viewers | `aiix_interface/viewers/` (`server.py`, `context.py`, `memory.py`, `xlibrary.py`) | `inference_context.py`, `commands.py`, `modules/xlibrary/view.py`, `test_context_viewer.py`, `test_memory_viewer.py`, `test_xlibrary_viewer.py` |
| Display formatting of agent text | `aiix_interface/output_format.py` | CLI `renderer.py`, TUI `views/base.py`, `test_output_format.py` |
| Workspace config/secrets | `aiix_interface/config.py` | `orchestration/workspace.py`, session config, frontend/backend secret stores |
| Optional feature modules | `src/aiix/modules/`, `src/modules/` | `bootstrap.py`, tool/context registries, module runtime and installer tests |
| xlibrary document store and librarian | `src/modules/xlibrary/store.py`, `module.py`, `docs/modules.md` | `model.py`, `search.py`, `extract.py`, `embedding.py`, `view.py`, `tools.py`, `desk.py`, `memory.py`, `context.py`, `archive.py`, `cli.py`, `resources/areas/xlibrary.md`, xlibrary tests |
| CLI | `aiix_cli/app.py` | `renderer.py`, CLI scripts |
| TUI shell (composer, interactions, status) | `aiix_tui/app.py` | `test_tui_interface.py` |
| TUI output presentation | `aiix_tui/views/` (`contract.py`, `base.py`), `aiix_tui/transcript.py` | engine registry in `views/__init__.py`, `test_tui_interface.py` |
| Deterministic workflow replay | `aiix_test/replay_producer.py`, `mock_agent.py` | `replay_runner.py`, `test_replay_module.py`, `tests/replays/` |

## Cross-layer change checklists

For a frontend workflow-package change, update all applicable layers:

1. the receiving endpoint's public `PortDataType` enum in `ports.py` and its typed
   payload in `event_contract.py`;
2. construction and correlation in `GatewayClient`;
3. dispatch/handler logic in `Orchestrator`;
4. runtime package translation in `GatewayEventSink` when applicable;
5. `InterfaceProtocol`, CLI, and TUI filtering/rendering/replay;
6. `docs/aiix.md` and focused regression scripts.

Preserve the request lifecycle: accepted requests receive a non-final handshake,
progress remains non-final, and exactly one result/error closes the request with the
same package-level `signature`.

For a new runtime work package:

1. add a deliberate member to the target receiver's public `PortDataType` enum and
   define its payload shape;
2. send it through a bound `RuntimeConduit`;
3. implement the target runtime's inbox handler;
4. distinguish admission from later `update`/`close` reports;
5. put waiting state in the requesting runtime's `RuntimeRequestController`;
6. add cancellation, overload, unknown-package, and recovery coverage.

For shell jobs, do not use this runtime-package checklist: jobs are manager-owned
work. Add a `TOOL_EXEC` handler/tool contract, acquire a shell-job scheduler lease
before publishing its signature-keyed spool, enforce session ownership, and cover
manager recovery/cancellation/retention.

## Data and configuration

- Session/runtime/message records: `src/aiix/domain/models.py`
- The default module owns six queues under `src/modules/memory/`, with one shared
  `memory.json` per workspace or an explicit `--load_memory <path>`. Configure
  `core.modules.memory.settings`, including `topic_memory_max_items`. The module
  owns fold fields and promotion. See `docs/memory.md`.
- Model-facing records: `src/aiix/domain/context_snapshot.py` (per-inference
  snapshot), `src/aiix/domain/context_graph.py` (graph records, `PromptPart`),
  `src/aiix/domain/inference.py` (canonical messages, tool calls, tool definitions)
- Filesystem repositories and layout: `src/aiix/storage/filesystem.py`
- Feature-module framework and guide: `src/aiix/modules/`, `docs/modules.md`
- Backend defaults: `src/aiix/config/default_config.json`
- Interface defaults: `src/aiix_interface/default_config.json`
- Agent working areas: `src/aiix/config/agent_areas.json`
- Area, behavior, tool, and internal prompts: `src/aiix/config/prompts/`
- Topic records and engine settings: `TopicNode` in `src/aiix/domain/context_graph.py`
  (stored on the main agent's `AgentRecord.context_graph`), leaf records in
  `src/aiix/domain/topics.py`,
  `src/aiix/config/topic_context.py` (reads `core.engine.topic_context_engine`)
- Workspace architecture reference: `docs/aiix.md`

The default user workspace is `$AIIX_HOME` or `~/.aiix`. Repository `data/`, caches,
build output, and root scratch files are not design authority and must not be removed
without an explicit request.

## Setup and verification

Install from the repository root:

```powershell
python -m pip install -e .
python -m pip install -e ".[tui]"
python -m pip install -e ".[xlibrary]"   # optional: PDF/Word text for xlibrary
```

Run without a provider call:

```powershell
$env:AIIX_MODEL_BACKEND = "mock"
aiixc
aiix
```

Focused architecture checks:

- ports/addressing: `python scripts/test_ports.py`
- workflow package/interface: `python scripts/test_interface_input.py`
- runtime wrapper/router/scheduler: `test_runtime_object.py`,
  `test_runtime_router.py`, `test_runtime_scheduler.py`
- recovery/retention: `test_runtime_recovery.py`,
  `test_runtime_recovery_metadata.py`, `test_runtime_retention.py`
- tools/confirmation: `test_core_tool_arguments.py`,
  `test_tool_confirmation.py`, `test_apply_patch_tool.py`
- delegation: `test_subagent_context.py`, `test_subagent_runtime.py`,
  `test_subagent_yield.py`, `test_multi_agent_session.py`
- iteration limit (evidence, self-check, user-approved extension, stuck
  hand-back): `test_iteration_limit.py`
- shell/background work: `test_shell_jobs.py`, `test_async_runtime_inputs.py`
- monitor list (runtime and job entries, startup recover/discard question, notice
  delivery to open sessions, expiry, seeding): `test_job_monitor.py`
- providers: `test_model_selection.py`, `test_openai_gateways.py`,
  `test_anthropic_gateway.py`
- frontends: `test_cli_mock_stream.py`, `test_cli_interrupt.py`,
  `test_tui_interface.py`
- mock-agent workflow replay: `test_replay_module.py`
- optional feature modules: `test_module_system.py`; module areas, tool groups,
  agent workspaces, shell guards, and confirmation hooks: `test_module_areas.py`
- xlibrary store, search, and tools: `test_xlibrary_store.py`,
  `test_xlibrary_search.py`, `test_xlibrary_tools.py`; desks, shell guard, library
  memory, and context blocks: `test_xlibrary_desk.py`; live librarian delegation:
  `test_xlibrary_module.py`; PDF/Word/OCR extraction and import text notes:
  `test_xlibrary_extract.py`; semantic search and zip bundles:
  `test_xlibrary_semantic.py`; library archives (`aiix-xlibrary export|import`):
  `test_xlibrary_archive.py`
- memory store and `--load_memory`: `test_memory_store.py`
- memory tools, worker, and memory runtime: `test_memory_tools.py`
- conversation memory and `recall_context`: `test_memory_conversation.py`
- lesson filing and frozen context: `test_memory_experience.py`
- memory replacement and evaluation: `test_memory_module.py`, `test_memory_recall.py`
- memory scope, backfill, concurrency, retries and projection: `test_memory_lifecycle.py`
- agent context dumps: `test_agent_context_dump.py`
- AIIX guide index/pages and `aiix_guide` tool: `test_aiix_guide.py`
- live context viewer (`/debug.context.show`): `test_context_viewer.py`
- live memory viewer (`/debug.memory.show`): `test_memory_viewer.py`
- live library viewer (`/debug.xlibrary.show`): `test_xlibrary_viewer.py`
- round/session cost estimate: `test_round_cost_status.py`
- realized context usage (`ctx` status, `/status`): `test_context_usage.py`
- output formatting layer (console-unsupported character folds): `test_output_format.py`
- organization cost (`/cost.today`): `test_org_cost.py`
- context graph records and snapshot projection: `test_context_graph.py`
- job/subagent indexing and the folding lens: `test_context_lens.py`
- topic memory references: `test_topic_attachments.py`
- context size limit and automatic compaction: `test_context_compaction.py`
- topic context frame: `test_topic_state.py`, `test_topic_runtime.py`,
  `test_topic_tools.py`, `test_topic_subdivide.py`, `test_topic_rollback.py`,
  `test_topic_curation.py`

The full regression pass is:

```powershell
$tests = Get-ChildItem scripts -Filter "test_*.py"
foreach ($test in $tests) {
  python $test.FullName
  if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
}
python scripts/smoke_concurrency.py
```

The default regression scripts use mocks/fakes and must not require live provider
credentials.

## Documentation maintenance

Update `docs/aiix.md` whenever an architectural boundary, ownership rule, lifecycle,
or primary execution flow changes. Update a narrower document when the change is
local to that subject, but keep `docs/aiix.md` and this routing guide consistent with
the implemented code. When a user-visible setting, command, or capability changes,
update its page in `src/aiix/config/guide/` (and the index row for a new topic) so
the agent's own guide stays true; follow `src/aiix/config/guide/guide-maintenance.md`.
When documentation and code disagree, establish the intended behavior from the task and tests, then make the code, tests, and relevant docs agree.

Development plans and design documents are local working files and are not
tracked: `docs/todos.md`, `docs/dev.md`, `docs/ACE.md`, `docs/*-plan.md`,
`docs/*-design.md` and `docs/*-implementation.md` are ignored by git and may be
absent from a checkout. Never commit them, and never point tracked docs or code
at them; describe implemented behavior in the reference docs above.
