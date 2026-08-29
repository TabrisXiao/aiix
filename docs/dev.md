# aiix Prototype Dev Plan

## 1. Purpose

This document tracks the current implementation plan for the `aiix` prototype backend.

It is meant to serve two roles:

- a progress tracker for the current work
- a shared context document that another agent can use to pick up a task later

## 2. Confirmed Prototype Decisions

These decisions are currently in scope for the prototype unless later updated.

- Language: `Python`
- Client transport: in-process typed `EventBus`; a future external UI needs a bridge
- Model providers: OpenAI and Anthropic through the routing model gateway
- Storage approach: filesystem-first
- SQLite: not implemented in the prototype now
- Secret handling: OS credential vault in `GatewayClient`, in-memory only inside backend
- Reference frontend language: optional `InterfaceProtocol` parser and command
  registry, composed by this repository's CLI/TUI wrappers
- Session config: default JSON file plus optional UI override
- Memory system: skipped for now
- Memory module: keep placeholder interfaces/signatures only
- Tooling: local backend tools, shell command only for the first tool
- User model: single local user
- Session runtime rule: one session-lifetime main Agent Runtime and one Standby
  Tool Runtime. A message received during active work becomes an ordered agent
  instruction rather than a busy rejection.
- Runtime control: `RuntimeObject` owns status, worker supervision, cancellation,
  instructions, and transient operations; the orchestrator owns/indexes all
  runtime objects. Its typed `RuntimeRouter` validates session-scoped status,
  cancel, instruction, and signed-result messages.
- TUI shutdown sends `request.orchestrator.terminate`; orchestrator teardown cancels
  and joins all runtimes and stops the registry notifier before frontend exit.
- Frontend runtime control: shared `/runtime.*` commands use typed gateway events
  for list/status/cancel/Agent Runtime instruction and opt-in lifecycle watching.
- Runtime recovery: workspace initialization marks orphaned nonterminal
  in-process records `lost`, records session/agent recovery metadata, and
  recreates stable hosts for non-stopped sessions before accepting work.
- Durable shell jobs: foreground and detached modes are managed by the process-wide
  `ShellExecutionRuntime` and use a signature-keyed directory in the owning
  session's flat `temp/` area. Detached jobs
  survive ordinary shutdown and support status, wait, bounded log read, cancel, and
  startup reattachment without per-job runtime records.
- Internet access: one orchestrator-owned `InternetAccessRuntime` serves bounded
  parallel `web_search`, `web_fetch`, and `artifact_read` operations. Only the
  subagent-only `internet_research` area advertises them; raw child work is private.
  Website requests have a 30-second total deadline, and retryable scheduler refusal
  leaves every later admitted mailbox item queued.
- Runtime retention: terminal records use age/per-session/global limits, while
  inactive operation and terminal job artifacts use age/byte quotas. Active or
  diagnostically corrupt artifacts are protected and quota shortfalls are visible
  in backend health.
  Workspace temp capacity is checked at session startup, and broad inactive-artifact
  cleanup requires explicit confirmation through `/temp.cleanup`.
- Tool operation rule: signed operations execute in the persistent runtime selected
  by trusted tool-definition metadata. Local tools use `ShellExecutionRuntime` and
  are exclusive by default; internet tools use the parallel `InternetAccessRuntime`.
  Normal tool calls and shell jobs do not get their own runtime records.
- Delegation rule: each delegated agent runs in a one-shot child `RuntimeObject`.
  Its transcript remains in a nested `AgentRecord`; its minimal runtime lifecycle
  remains queryable after the live wrapper is removed.
- Complexity target: keep the prototype simple and easy to change later

## 3. Working Principles

- Keep the code modular even if the first implementation is small.
- Prefer simple standard-library solutions where possible.
- Add clear comments to functions so later refactors are easier.
- Avoid over-designing persistence or memory before real usage exists.
- Keep all client-facing communication aligned with the `cliui` request/signal/event contract.
- Keep all model-specific and API-specific behavior inside the model gateway so the rest of the runtime and application code stays blind to provider details.

## 4. Initial File/Module Direction

Planned Python package root:

```text
src/aiix/
  boundary/
    stdio_server.py
  application/
    session_service.py
  runtime/
    agent.py
    model_gateway.py
    tool_registry.py
    shell_tool.py
    memory.py
  security/
    secret_store.py
  config/
    default_session.json
    session_config.py
  storage/
    base.py
    filesystem.py
  domain/
    models.py
    protocol.py
```

Notes:

- `storage/` should be interface-first so another backend can replace filesystem storage later.
- `security/secret_store.py` should keep API keys in memory and outside normal storage.
- `config/default_session.json` should define the default provider/model/runtime settings.
- `memory.py` should contain placeholder signatures only in this phase.
- `stdio_server.py` should own request parsing and response/event emission, not agent logic.

## 5. Task Board

### Task 1: Create Python project scaffold and core protocol/domain foundation

Status: `completed`

Goal:

- create the initial Python package layout
- add core data models and protocol message helpers
- add a minimal app entry point
- keep implementation lightweight and easy to extend

Expected output:

- Python package directories under `src/aiix`
- `pyproject.toml`
- protocol/domain model modules
- placeholder module files for app/runtime/storage pieces

Completed notes:

- created the initial Python package scaffold under `src/aiix`
- added shared protocol envelope helpers in `src/aiix/domain/protocol.py`
- added simple domain records in `src/aiix/domain/models.py`
- added the first `stdio` boundary loop in `src/aiix/boundary/stdio_server.py`
- verified `request.backend.status_check` returns `signal.accepted` and `signal.backend.status`

### Task 2: Implement filesystem storage module

Status: `completed`

Goal:

- create storage interfaces
- add a filesystem-backed implementation for sessions and messages
- keep format simple and human-inspectable

Expected output:

- storage base interfaces
- filesystem storage adapter
- simple on-disk JSON persistence layout

Completed notes:

- expanded storage interfaces with simple list operations needed by the prototype
- added `FilesystemStorageProvider` with JSON-backed repositories for sessions,
  runtime lifecycles, messages, and profiles
- kept the storage layout human-inspectable and easy to replace later

### Task 2A: Add in-memory secret store boundary

Status: `completed`

Goal:

- add a dedicated module for runtime secrets such as API keys
- keep secrets outside filesystem storage and normal domain records
- make the model gateway depend on a clear secret access seam later

Expected output:

- secret store interface
- in-memory secret store implementation
- design notes in the architecture spec

Completed notes:

- documented the secret-handling design in `docs/spec.md`
- reserved `src/aiix/security/secret_store.py` as the runtime secret boundary
- confirmed prototype rule that raw secrets are memory-only and not persisted

### Task 3: Implement session and run services

Status: `completed`

Goal:

- create and load sessions
- enforce one active run per session
- track run lifecycle in a simple way

Expected output:

- session service
- run service
- run/session state transitions

Completed notes:

- session service now creates, loads, lists, and updates sessions
- session service also persists session-owned messages for the current prototype phase
- superseded: `RunService` and persisted run records were deleted during the
  RuntimeObject hard cutover
- the session Agent RuntimeObject now enforces one active turn and owns its status

### Task 4: Add OpenAI-backed model gateway

Status: `completed`

Goal:

- create a simple model gateway abstraction
- add an OpenAI implementation first
- keep API integration isolated from the rest of the runtime

Expected output:

- model gateway base interface
- OpenAI implementation
- simple request/response mapping

Completed notes:

- `OpenAIChatCompletionModelGateway` and `OpenAIResponseModelGateway` read the
  API key from the shared in-memory secret store
- model catalog entries select Chat Completions or Responses independently
- added clear configuration errors for missing secrets or missing package support
- kept the API surface intentionally small with one simple text-generation method
- triage and the main runtime loop now rely on the model gateway boundary instead of reading model-provider details directly

### Task 5: Add shell-command tool support

Status: `completed`

Goal:

- register one tool for shell command execution
- keep the execution path narrow and explicit
- return normalized tool results to the agent runtime

Expected output:

- shell tool module
- tool registry
- normalized tool result model

Completed notes:

- tool registry now stores tool definitions and normalized handlers
- added `ToolDefinition` and `ToolResult`
- added the first registered tool: `shell_command`
- added a default registry builder for the prototype runtime

### Task 6: Implement a simple agent runtime loop

Status: `completed`

Goal:

- accept one user message
- load stored session context
- call the model
- inspect the model response for function calls
- if functions are requested, execute them and feed results back to the model
- continue until the model returns a normal assistant response
- persist the final assistant message and update run status

Expected output:

- simple orchestrator
- iterative model/tool loop
- final assistant response persistence
- run status updates

Completed notes:

- agent runtime now starts a run, saves the user message, and loads stored session history
- the runtime calls the model, checks for tool calls, executes them, and feeds tool results back
- the loop continues until the model returns a normal assistant response without tool calls
- the final assistant response is persisted and the run is marked completed
- runtime failures mark the run as failed

### Task 7: Implement stdio protocol server

Status: `completed`

Goal:

- read newline-delimited protocol messages from stdin
- write signals and events to stdout
- route requests into application services

Expected output:

- stdio server loop
- request validation
- protocol event emission

Completed notes:

- stdio server now handles `request.backend.status_check`
- added `request.session.create`
- added `request.run.message`
- added `request.session.stop`
- added `request.run.stop`
- stdio request handling now routes into the shared application services and runtime

### Task 8: Wire the prototype end to end and add a basic smoke test path

Status: `completed`

Goal:

- run the backend locally
- create a session
- send a message
- confirm protocol shape and storage behavior

Expected output:

- basic manual run instructions
- simple smoke-test path

Completed notes:

- added `scripts/smoke_stdio.py` for an end-to-end stdio smoke test
- added `docs/smoke-test.md` with a simple local run path
- added a mock model backend mode so the smoke test can run without a live API key

### Task 9: Add interactive CLI client for end-to-end local use

Status: `completed`

Goal:

- provide a human-friendly CLI that talks to the backend through stdio
- support optional protocol logging modes
- support overriding the session API key from the command line

Expected output:

- interactive CLI client module
- launcher path matching the requested usage
- masked schema printing in CLI log output

Completed notes:

- added `src/aiix_cli/` (originally `src/aiix/cli.py`) as an interactive stdio protocol client
- installed the plain frontend as the `aiixc` command
- added `--log` with `raw` and scaffolded `format` output modes
- masked `api_key` in CLI log output while still forwarding the real value to the backend
- added `--api_key` to override the session API key on startup
- replaced frontend-specific parsing with the shared `InterfaceProtocol`
- added hierarchical `/parent.subcommand` registration and lookup
- added `/secret.*` commands with opaque confirmation continuations
- wired CLI numbered interactions through `resolve_confirmation(id, accepted)`
- kept raw secret values out of `InterfaceResponse` and renderer payloads

### Task 10: Add tool-call events, approval flow, and framed stream transport

Status: `completed`

Goal:

- notify the client when the agent requests a tool call
- support approval-required tool calls through a dedicated request/reply flow
- stream tool stdout/stderr outside the normal newline-delimited JSON event shape

Expected output:

- protocol events for tool call requested, started, completed, and failed
- request path for client confirmation replies
- run status support for `waiting_instruction`
- framed stdio transport design and initial implementation plan

Notes:

- control-plane messages stay as normal protocol envelopes
- stream-plane payloads should use framed transport messages with metadata such as `stream_id`, tool `signature`, `channel`, and `sequence`
- CLI should display informational tool events automatically and only respond when confirmation is required

Completed notes:

- added framed stdio transport helpers for JSON control messages and plain-text stream chunks
- added runtime tool lifecycle events for tool requested, started, completed, and failed
- added streamed stdout/stderr forwarding from the shell tool through the runtime event sink
- updated the CLI to consume framed transport messages and print live tool stream output
- added a mock-backed CLI stream test script for the new flow

### Task 11: Implement interactive tool confirmation state and request handling

Status: `completed`

Goal:

- persist pending tool interactions while a run is paused
- accept `request.tool.confirm` from the client
- resume or reject the paused tool call based on the user decision

Expected output:

- backend-owned pending interaction state
- request handling for `request.tool.confirm`
- end-to-end resume path from `waiting_instruction`
- clear error handling for unknown or stale tool confirmation replies

Notes:

- the current policy layer already exists
- the current default policy allows all tool calls, so this task should focus on the paused-flow mechanics
- later policies should be able to reuse the same interaction storage and resume path
- this backend tool-confirmation task is separate from frontend-local command
  confirmation in `InterfaceProtocol`; its tool `signature` and
  `request.tool.confirm` must not reuse a command continuation ID
- pending interactions are persisted before the frontend sees them and removed
  only after the waiting worker consumes the decision; cancellation wakes it

### Task 12: Strengthen recovery payloads and paused-run resume metadata

Status: `completed`

Goal:

- store enough recovery metadata to reconcile paused or interrupted runtime
  operations safely
- make recovery payloads useful for tool confirmation and future resume work

Expected output:

- richer `recovery_payload` updates during run execution
- recovery metadata for pending tool interactions
- clear restore rules for active, waiting, interrupted, and failed runtime
  operations

Notes:

- keep the payload small and backend-owned
- prefer milestone state over full transcript duplication
- active turns and pending confirmations store only identity/status milestones;
  startup moves abandoned entries to explicit interrupted history

### Task 13: Add confirmation and recovery smoke tests

Status: `completed`

Goal:

- cover the remaining high-risk runtime flows with repeatable tests
- verify confirmation replies and resume behavior through the real protocol boundary

Expected output:

- smoke tests for approval-required tool calls
- smoke tests for rejected tool calls
- smoke tests for paused-run recovery behavior

Notes:

- tests should continue to use the mock model path where possible
- prefer inspection-friendly scripts that another agent or developer can run locally
- `test_tool_confirmation.py` and `test_runtime_recovery_metadata.py` cover these paths

### Task 14: Add richer runtime inspection and trace views

Status: `completed`

Goal:

- make it easier to inspect turns, tool events, and paused state while developing
- improve debugging without changing the core runtime loop again

Expected output:

- clearer formatted CLI inspection for confirmation-required turns
- optional trace or inspect commands later if needed
- documentation for the most useful demo and inspection scripts
- shared CLI/TUI runtime catalog, status, control, and lifecycle watch output

Notes:

- keep the normal chat path simple
- avoid adding heavy persistence just for tracing
- `/runtime.*` controls are shared, and CLI/TUI use the same numbered,
  default-deny interaction contract

## 6. Progress Notes

### Current State

- architecture spec exists in `docs/spec.md`
- dev plan exists in `docs/dev.md`
- Python project scaffold exists under `src/aiix`
- typed in-process `EventBus` protocol loop exists
- status check request path has been smoke-tested with Python 3.12
- secret handling is designed as an in-memory module, not part of filesystem storage
- session configuration now uses a default JSON file plus safe UI overrides
- filesystem storage, session services, OpenAI gateways, and shell tool support are implemented
- agent runtime loop is implemented for both direct responses and iterative tool-calling responses
- in-process event flow and repeatable smoke-test paths are implemented
- interactive CLI testing path is implemented
- tool-call events and framed tool stream transport are now implemented in the prototype
- tool-call confirmation now goes through a dedicated policy layer with an allow-all default
- sessions now inject backend-generated runtime environment heads-up context as a `system` message
- runtime environment inspection is provided as injected context, not as a model-callable tool
- model-specific and API-specific handling is expected to stay inside the model gateway instead of leaking into runtime or application services
- frontend text parsing, dotted commands, terminal commands, and local
  confirmation continuations now live in `aiix_interface.InterfaceProtocol`
- CLI secret overwrite/clear confirmation uses an opaque one-time ID; the TUI
  wrapper design consumes the same toolkit contract, while third-party frontends
  may use it or integrate directly with the backend `EventContract`
- interactive backend tool confirmation now has durable pending state,
  cancellation, stale/unknown reply errors, CLI commands, and a TUI inline picker
- recovery metadata records active-turn and confirmation milestones and
  reconciles abandoned work as interrupted without replaying model calls
- detached job completions are delivered once at an agent safe checkpoint

### Update Rule

When a task starts or finishes:

- update the task status in this file
- add a short note in this section if the decision changes implementation direction

## 7. Handoff Notes For Other Agents

If another agent continues from here, it should:

1. read `docs/spec.md`
2. read this file
3. continue from the first task marked `in_progress`
4. keep the prototype simple instead of filling every planned module in depth

## 8. Immediate Next Step

The RuntimeObject refactor roadmap is complete: runtime ownership, scheduling,
retention, detached-job notification, tool confirmation, recovery milestones,
and shared inspection controls are implemented and covered by regression scripts.
Future SQLite storage, external wire transport, and broader memory work are
separate product changes rather than legacy refactor steps.
