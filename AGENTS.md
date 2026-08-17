# aiix Repository Guide

This file is the fast orientation and routing map for Codex sessions in this
repository. Keep it concise and durable. Put detailed design in `docs/` and link
to it from here instead of copying large specifications into this file.

## What This Project Is

`aiix` is a Python 3.11+ prototype for a local, backend-first AI agent assistant.
It has one backend/orchestration core and multiple thin frontends. The current CLI
and TUI run in-process with the backend and communicate through a typed
three-plane `EventBus`; a future out-of-process UI can bridge the same event
contract over a wire.

The four top-level Python packages have deliberately separate responsibilities:

- `src/aiix/`: backend domain, orchestration, runtime, storage, configuration,
  security, and application wiring. It must not contain frontend behavior.
- `src/aiix_interface/`: optional frontend-side input language, commands,
  configuration, secret-vault integration, event construction, and correlation.
- `src/aiix_cli/`: CLI input/render loop over `aiix_interface`.
- `src/aiix_tui/`: Textual TUI over the same interface and event bus.

Read `docs/spec.md` for the full architecture frame. Treat it as design intent;
for exact current behavior, verify the relevant implementation and regression
script because some planning notes may lag the code.

## First Steps For Any Task

1. Run `git status --short` and preserve unrelated user changes and generated
   files. Root scratch Markdown/JSON files may be intentionally untracked.
2. Read only the task-relevant document(s) from the routing sections below.
3. Trace the current implementation from `src/aiix/bootstrap.py` before changing
   cross-cutting wiring.
4. Prefer the typed contracts and domain models already present; do not introduce
   parallel dictionaries, parsers, transports, or lifecycle systems.
5. Run the narrowest relevant regression scripts, then the full regression pass
   for cross-layer changes.

## Core Execution Path

The normal chat path is:

```text
CLI/TUI input
  -> aiix_interface.InterfaceProtocol
  -> aiix_interface.GatewayClient
  -> typed Event on EventBus input/emergency plane
  -> Orchestrator dispatch loop
  -> session-lifetime RuntimeObject wrapping AgentRuntime -> ModelGateway
  -> RuntimeToolGateway -> signed request.tool.exec back through EventBus
  -> session-lifetime Standby Tool Runtime operation worker
  -> typed signals/info/stream chunks on EventBus output plane
  -> one frontend renderer consumer
```

Start at these files when tracing the path:

- Composition and dependency graph: `src/aiix/bootstrap.py`
- Event envelope, payloads, event types, and source rules:
  `src/aiix/orchestration/event_contract.py`
- Queue planes and output serialization: `src/aiix/orchestration/event_bus.py`
- Dispatch, concurrency, run workers, interrupts, and tool execution:
  `src/aiix/orchestration/orchestrator.py`
- Runtime lifecycle, worker supervision, operations, and active-object indexing:
  `src/aiix/runtime/runtime_object.py`, `runtime_registry.py`, and
  `runtime_scheduler.py`
- Terminal lifecycle-record retention and reserved-temp quotas:
  `src/aiix/runtime/runtime_retention.py`, `storage/base.py`, and
  `storage/filesystem.py`
- Model/tool iteration loop and message persistence: `src/aiix/runtime/agent.py`
- Frontend correlation and request lifecycle:
  `src/aiix_interface/gateway_client.py`
- Shared input/command/confirmation language:
  `src/aiix_interface/protocol.py` and `src/aiix_interface/commands.py`

## Architectural Invariants

Preserve these unless the task explicitly changes the architecture and updates its
design documentation:

- One core, multiple frontends: all frontends use the same orchestration layer.
- One gateway conduit: frontend/backend and runtime/orchestrator communication
  crosses `EventBus` using typed `Event` objects from the closed `EventType` and
  `Payload` set.
- Three planes: ordinary requests and internal tool requests use input; run stop
  and runtime cancellation use emergency and are drained first; all replies and
  stream chunks use output.
- The orchestrator stays responsive: slow agent runs and tool executions happen on
  workers, not on the dispatch loop.
- Runtime and operation creation must acquire a `RuntimeScheduler` lease before
  publishing a record, worker, or artifact. Saturation is an explicit typed
  rejection; dependency meaning remains runtime-owned.
- Retention may delete only still-terminal records and verified inactive children
  of `temp/operations` or `temp/jobs`. Never prune live runtime IDs, active
  operation directories, nonterminal/corrupt jobs, or paths outside those roots.
- The main agent and Standby Tool Runtime live for the session lifetime. A second
  user message during active inference is accepted as an ordered instruction;
  it emits `signal.agent.instruction` (`queued`, then `applied` or `rejected`).
- RuntimeObject owns worker supervision, status, cancellation, instruction queues,
  and transient operations. The orchestrator owns/indexes runtime objects and
  routes typed control/results through `RuntimeRouter`; it does not manage their
  threads or infer dependencies.
- Frontend runtime controls use `request.runtime.*` events and the same internal
  `RuntimeRouter`. List/status/control replies preserve request correlation;
  lifecycle projection is opt-in through `/runtime.watch` and never broadcasts by
  default.
- Workspace startup reconciles orphaned nonterminal runtime records before
  admission. Stable main-agent/tool hosts are reset for non-stopped sessions;
  one-shot subagents remain `lost` and are never blindly replayed. Healthy
  supervisor-backed shell jobs are reattached from their durable manifests.
- Tool calls are signed transient operations inside the Standby Tool Runtime, not
  separate runtime records. They are exclusive by default unless their
  `ToolDefinition.concurrency_class` opts into another class.
- Every shell command creates a child Job Runtime under `temp/jobs`. Foreground
  mode waits and streams; `mode: "job"` returns immediately. Detached jobs
  survive ordinary shutdown, but explicit job cancel or session stop terminates
  the command process tree. Full logs stay on disk; model results use bounded
  tails or paged reads.
- Request dependencies are transient state in the requesting runtime's
  `RuntimeRequestController`; the orchestrator routes signatures but does not
  interpret dependency edges or retain responses. Signed response waiting and
  delivery are owned by that controller; there is no global waiter registry.
- Each delegation creates a one-shot Subagent Runtime parented to the requesting
  Agent Runtime. The nested `AgentRecord` owns transcript/history; the terminal
  `RuntimeRecord` owns only operational identity and lifecycle.
- Cancellation is cooperative for the model loop and immediate for a live shell
  subprocess. Keep cancellation checks around model calls, iterations, and tools.
- `AgentRuntime` advertises tool definitions but never executes tools directly.
  Its required gateway inverts every execution back to the orchestrator-owned
  Standby Tool Runtime; there is no standalone execution fallback.
- The main agent has shell plus delegation. The coding subagent has shell plus
  structured `apply_patch` and cannot recursively delegate. Detailed subagent
  context must not leak into the main agent conversation.
- Sessions are topic boundaries. A session record owns its agents, messages,
  command-tool history, configuration, metadata, and recovery payload. Active
  turn lifecycle belongs exclusively to RuntimeObject.
- Persistence goes through repository/storage interfaces. Filesystem storage is
  the current adapter; do not make services depend on filesystem-specific types.
- Frontend and backend secrets are separate: the interface may persist credentials
  in the OS vault, while the backend holds provider secrets only in
  `InMemorySecretStore`. Never persist or emit raw secret values.
- The frontend prepares the integrated workspace `config.json`; the orchestrator
  reads only the `core` section after `request.workspace.init`. The default user
  workspace is `$AIIX_HOME` or `~/.aiix`, not the repository's ignored `data/`
  directory unless a test or caller explicitly selects it.
- Provider-specific request/response translation stays inside model gateways.
  Runtime and orchestration code operate on canonical inference/message/tool
  structures.
- Refactors use hard cutovers. Do not retain old schema readers, adapter names,
  import aliases, launchers, protocol spellings, or parallel runtime-routing
  paths. Update every in-repository caller and test in the same change, then
  delete the superseded implementation.

## Code Routing By Problem

| Problem or change | Read first | Usually change or verify |
| --- | --- | --- |
| Application composition, lifecycle, tool availability | `src/aiix/bootstrap.py`, `src/aiix/unit.py` | `build_application`, `build_orchestrator`, unit start/stop ordering |
| Event type, payload, correlation, request lifecycle | `docs/event-communication-contract.md` | `src/aiix/orchestration/event_contract.py`, `event_bus.py`, `event_sink.py`, orchestrator handler, `GatewayClient` |
| Runtime lifecycle, recovery, frontend controls, instruction behavior, interrupt, tool inversion | `refactor.md`, `docs/spec.md` sections 6.2.1, 8.1, 9 | `runtime_object.py`, `runtime_registry.py`, `runtime_router.py`, `orchestrator.py`, `gateway_client.py`, `commands.py`, `scripts/test_runtime_recovery.py`, `scripts/test_runtime_router.py`, `scripts/test_runtime_frontend.py`, `scripts/smoke_concurrency.py` |
| Sessions, agents, messages, turn summaries, resume/recovery | `docs/spec.md` sections 9-12 | `domain/models.py`, `session_service.py`, `runtime/runtime_object.py`, `storage/base.py`, `storage/filesystem.py` |
| Model routing or provider translation | `src/aiix/config/default_config.json` | `runtime/model_gateway.py` (OpenAI Chat Completions + Responses), `runtime/anthropic_gateway.py`, `config/models.py`, provider test scripts |
| Agent loop, tool calls, approvals | `docs/spec.md` sections 6.3 and 8.2 | `runtime/agent.py`, `tool_policy.py`, `tool_registry.py`, `orchestration/event_sink.py`, `orchestration/tool_confirmation.py` |
| Prompts, triage, agent profile | `src/aiix/config/agent_profiles.json` | `config/prompt_collection.py`, `config/prompts/`, `runtime/triage.py`, `session_service.apply_triage_result` |
| Context assembly or memory | `docs/ACE.md` | `runtime/agentic_context_engineering.py`, `runtime/memory.py`, `inference_context.py`, `domain/inference.py` |
| Delegation or subagent isolation | `docs/subagent.md` | `runtime/subagent.py`, `delegate_tool.py`, `config/subagent_profiles.*`, `scripts/test_subagent_context.py` |
| Shell execution, durable jobs, safety, or structured edits | `thoughts.md`, `docs/subagent.md` sections 8 and 15 | `runtime/shell_execution.py`, `shell_job_runner.py`, `shell_tool.py`, `tool_policy.py`, `apply_patch_tool.py`, `scripts/test_shell_jobs.py` |
| Surprising platform/provider/runtime exception | `docs/exception.md` | Verify the implementation and regression references in the matching `EXC-NNN` entry |
| Shared command/input behavior | `docs/interface-protocol.md` | `aiix_interface/protocol.py`, `commands.py`, `gateway_client.py` |
| Workspace config, model selection, frontend secrets | `docs/interface-protocol.md` sections 6-7 | `aiix_interface/config.py`, `default_config.json`, `secrets.py`, backend `orchestration/workspace.py` |
| CLI behavior or rendering | `README.md` | `aiix_cli/app.py`, `renderer.py`, `clipboard.py` |
| TUI layout or interaction | `docs/tui.md` | `aiix_tui/app.py`, `scripts/test_tui_interface.py` |
| Planned work and known incomplete flows | `docs/dev.md` current state/task board | Verify against code and tests before assuming a listed status is current |

## Contract Change Checklist

An event-contract change is cross-layer. Update all applicable pieces together:

1. `EventType` and its typed payload in
   `src/aiix/orchestration/event_contract.py`.
2. Event construction/correlation in `aiix_interface/gateway_client.py`.
3. Dispatch and handler logic in `aiix/orchestration/orchestrator.py`.
4. Output translation in `aiix/orchestration/event_sink.py`.
5. Frontend filtering/rendering and replay behavior in `aiix_interface`, CLI, and
   TUI as applicable.
6. `docs/event-communication-contract.md` and targeted regression scripts.

Maintain the handshake rule: every frontend request gets exactly one first reply,
normally `signal.accepted`, `signal.busy`, or `signal.error`, with the same
`request_id`. Keep `session_id`, `turn_signature`, tool-operation `signature`, and stream
metadata stable through their lifecycle.

## Data And Configuration Notes

- Canonical persisted structures live in `src/aiix/domain/models.py`; canonical
  model-facing structures live in `src/aiix/domain/inference.py`.
- Filesystem storage writes one self-contained JSON file per session plus separate
  profile and memory records. Writes are atomic in `storage/filesystem.py`.
- Bundled backend defaults: `src/aiix/config/default_config.json`.
- Bundled interface defaults: `src/aiix_interface/default_config.json`.
- Agent and subagent definitions: `src/aiix/config/agent_profiles.json` and
  `subagent_profiles.json`.
- Prompt names are resolved by `PromptCollection`; when adding a prompt, update the
  relevant profile/config reference and package-data assumptions in
  `pyproject.toml` if the location or file type changes.
- `data/`, `__pycache__/`, build output, and root scratch artifacts are not source
  files. Do not use them as design authority or delete them without an explicit
  request.

## Setup And Verification

Install from the repository root:

```powershell
python -m pip install -e .
# Include the TUI dependency when needed:
python -m pip install -e ".[tui]"
```

Run locally without a provider call:

```powershell
$env:AIIX_MODEL_BACKEND = "mock"
aiix       # Textual TUI (requires the `tui` extra)
aiixc      # Plain CLI
```

Most tests are executable assertion scripts, not pytest tests. Run a focused
script while iterating. The full documented regression pass is:

```powershell
$tests = Get-ChildItem scripts -Filter "test_*.py"
foreach ($test in $tests) {
  python $test.FullName
  if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
}
python scripts/smoke_concurrency.py
```

Useful focused checks:

- Event/interface/commands: `test_interface_input.py`,
  `test_core_tool_arguments.py`
- Secrets: `test_interface_secret.py`, `test_cli_prompt.py`
- CLI streams and cancellation: `test_cli_mock_stream.py`,
  `test_cli_interrupt.py`
- Runtime lifecycle/control: `test_runtime_object.py`, `test_runtime_recovery.py`,
  `test_runtime_router.py`, `test_runtime_frontend.py`, `test_shell_jobs.py`
- Models: `test_model_selection.py`, `test_openai_gateways.py`,
  `test_anthropic_gateway.py`
- Tools: `test_apply_patch_tool.py`
- Delegation/context: `test_subagent_context.py`,
  `test_multi_agent_session.py`
- TUI: `test_tui_interface.py`

These checks use mocks/fakes and should not need provider API keys. Do not add a
live API call to the default regression path.

## Documentation Maintenance

When behavior or a boundary changes, update the closest detailed document rather
than expanding this file indefinitely:

- Overall boundaries and runtime flow: `docs/spec.md`
- Exact event catalog and lifecycle: `docs/event-communication-contract.md`
- Interface language/config/secrets: `docs/interface-protocol.md`
- Memory/context design: `docs/ACE.md`
- Delegation: `docs/subagent.md`
- TUI: `docs/tui.md`
- Test commands: `docs/smoke-test.md`
- Work status and known gaps: `docs/dev.md`
- Cross-cutting special cases and misleading symptoms: `docs/exception.md`

If documentation and implementation disagree, establish the intended behavior
from the task and tests, make them consistent, and call out any unresolved design
decision instead of silently preserving two competing contracts.
