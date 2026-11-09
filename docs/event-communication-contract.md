# aiix Event Communication Contract

## 1. Purpose

This document defines the typed events exchanged through the aiix `EventBus`.
The bus is the communication seam both:

- internally, between the agent runtime, orchestrator, services, tool execution,
  and delegated subagents
- externally, between the orchestration layer and an in-process frontend or a
  future frontend transport bridge

It is intentionally narrower than [spec.md](spec.md). The goal here is to
describe:

- which producers and consumers may use each `EventBus` plane
- the typed `Event` envelope and source signatures
- what request, signal, information, and stream events exist
- how request correlation and lifecycle work
- how internal tool inversion and frontend exchange share the same contract
- what is implemented now versus what is planned later

The authoritative implementation is
[`aiix.orchestration.event_contract`](../src/aiix/orchestration/event_contract.py);
[`aiix.orchestration.event_bus`](../src/aiix/orchestration/event_bus.py) owns its
three queue planes. Events are frozen, slotted Python objects in-process. A future
wire bridge may serialize the same logical contract and add transport-only
metadata; those wire fields are not part of the in-process event.

## 2. Contract Scope and Participants

The orchestration layer is responsible for:

- session creation and lifecycle
- run lifecycle
- model calls
- tool execution
- tool stdout/stderr streaming
- persistence of backend-owned state

The frontend is responsible for:

- collecting user input
- translating user intent into typed requests, either with `aiix_interface` or a
  frontend-specific contract adapter
- rendering backend signals, events, and stream output
- sending tool confirmation responses for confirmation-required calls

Internal producers and consumers also use the contract:

- the agent runtime emits `request.tool.exec` so the orchestrator, rather than the
  runtime, executes tools
- the orchestrator emits lifecycle `signal.*`, content `info.*`, and
  `stream.chunk` events
- delegated subagents emit bracket events identified by `source: subagent`

Every participant treats the orchestration layer as an event-driven engine. An
action becomes a `request.*` event; the resulting workflow produces `signal.*`
events (handshakes, status, and progress), `info.*` events (content such as
`info.run.response`), and stream chunks.

### 2.1 Concurrent Request Handling

The orchestrator keeps consuming events at all times. It does **not** stop reading
the bus while a run is in progress. This has three consequences producers and
frontends can rely on:

- **Session-lifetime agent runtime.** A session has one persistent main-agent
  runtime. If a frontend sends another `request.run.message` while it is active,
  the orchestrator replies with `signal.accepted`, queues the content as an
  instruction, and emits `signal.agent.instruction` (`queued`, followed by
  `applied` or `rejected`). The active turn remains the sole producer of its final
  `info.run.response`.
- **Interrupts land mid-run.** `request.run.stop` is sent on the **emergency
  plane** (§7.2.2) and is serviced ahead of any queued input while the run is still
  executing. The active run unwinds cooperatively — and any live shell subprocess
  is killed — ending with `signal.run.status` = `interrupted`.
- **Frontend termination closes runtime ownership.** TUI teardown sends the
  emergency `request.orchestrator.terminate` package; its final acknowledgement is
  emitted before dispatch exits and every live runtime wrapper is cancelled, joined,
  and released.
- **Independent requests run in parallel.** Requests that do not target the busy
  session's run — `request.orchestrator.status`, `request.secret.*`,
  `request.session.create`, and stopping a *different* session — are answered
  immediately even while a run is active.

A frontend can therefore keep its composer live during a run: sending more input
is safe, and the orchestrator will answer each request on its own merits. The
runtime can also submit internal tool-execution requests while its run worker is
active.

### 2.2 Optional frontend language actions are not backend events

`aiix_interface` is an optional reusable frontend module, not part of the
`EventBus` contract. This repository's CLI and TUI wrappers
compose [`InterfaceProtocol`](interface-protocol.md) for input classification,
dotted `/commands`, and local `!terminal` execution. `GatewayClient` performs
request construction and correlation for those wrappers.

A different frontend may use the same module or implement its own parser and
client against the typed event contract. In either case, only typed events cross
the orchestration boundary.

When a frontend adopts the module, `InterfaceProtocol.handle_input()` returns a
frontend-local `InterfaceResponse`. Its optional `directive` tells the wrapper to
act:

- `quit` — leave the frontend loop
- `clear` — clear frontend presentation
- `interact` — present the numbered options in `data.interaction`, then call
  `resolve_confirmation(id, accepted)`

The confirmation ID is an opaque, one-time handle for the exact deferred local
command. It is needed so asynchronous frontends cannot approve the wrong pending
operation. It never contains secret values. This ID is not a backend `request_id`
or a tool signature, and must not be sent through `request.tool.confirm`.

## 3. EventBus Conduit

### 3.1 Current in-process conduit

The current prototype shares one in-process `EventBus` among the orchestration
layer, runtime, tool-execution flow, and frontend adapter. It carries contract
events as typed Python objects; there is no serialization hop on the active run
path.

`EventBus` has three planes:

- **input plane** — normal inbound requests. Frontends put user and lifecycle
  requests here; the runtime also puts its internal `request.tool.exec` here
  (§6.9).
- **emergency plane** — highest-priority inbound control (`put_emergency`),
  drained ahead of the input plane on every dispatch tick. Used for
  `request.run.stop` (§7.2.2).
- **output plane** — outbound `signal.*`, `info.*`, and `stream.chunk` events,
  drained by the frontend's single consumer (`poll_output`).

A frontend must translate user intent into typed contract requests and render the
messages it drains from the output plane. It may do that through its own adapter.
The reference CLI/TUI composition instead gives text to `InterfaceProtocol`,
honors its explicit frontend directives, and lets `GatewayClient` map protocol
actions onto the right inbound plane while tracking frontend-side correlation and
run state. Backend lifecycle and concurrency remain in the orchestration layer.

The output queue may additionally contain frontend-local `RenderNotice` objects
used to order chrome, protocol responses, and request traces with contract
events. A `RenderNotice` is not an `Event` and is outside this contract.

### 3.2 A future external transport

A separate-process frontend is not wired today. Adding one means bridging
the same `EventBus` contract over a wire — for example a framed stdio or
WebSocket adapter that reads inbound envelopes onto the input/emergency planes and
writes the output plane back out. The bridge serializes the logical event and may
add transport metadata such as schema version, wire-message ID, timestamp,
direction, or stream sequence. Those fields do not change the in-process
contract.

## 4. Typed Event Envelope

Every item participating in orchestration communication is an immutable typed
`Event`:

```python
@dataclass(slots=True, frozen=True)
class Event:
    type: EventType
    source: Source
    payload: Payload = Empty()
    request_id: str | None = None
    session_id: str | None = None
    turn_signature: str | None = None
```

Required fields:

- `type` — a member of the closed `EventType` enum
- `source` — the producing subsystem
- `payload` — the typed payload dataclass matched to `type`

Optional correlation fields:

- `request_id`
- `session_id`
- `turn_signature`

`schema_version`, wire-message `id`, `timestamp`, `direction`, and stream
`sequence` are deliberately absent. They are transport concerns that a future
wire bridge can add. In-process direction is derived from `source`, and the queue
preserves stream-chunk order.

### 4.1 The `source` signature

Every event carries a `source` naming the subsystem that produced it:

- `frontend` — a user-driven request from the frontend (chat turns, commands,
  secrets, session lifecycle, `request.run.stop`)
- `agent_runtime` — an internal `request.tool.exec` the runtime raised so the
  orchestrator executes a tool on its behalf (§6.9)
- `orchestrator` — outbound orchestration/service signals, information, and stream
  events
- `subagent` — delegated-subagent bracket events (§7.12)

The source also establishes the permitted direction: `frontend` and
`agent_runtime` produce inbound requests; `orchestrator` and `subagent` produce
outbound events. Consumers route by `type` and correlation first and may use
`source` for validation, grouping, or display.

Example:

```python
Event(
    type=EventType.RUN_MESSAGE,
    source=Source.FRONTEND,
    payload=RunMessage(content="what's my python version?"),
    request_id="req_123",
    session_id="sess_123",
)
```

## 5. Correlation Rules

All producers and consumers should preserve `request_id` across one request
lifecycle.

Rules:

- one frontend action creates one new `request_id`
- all resulting events reuse that `request_id`
- session-scoped work also carries `session_id`
- turn-scoped work also carries the caller-owned `turn_signature`
- an internal runtime request is routed by `(source_runtime_id, signature)`; its
  inherited `request_id` is only for projecting observable events to the frontend
- do not assume a simple request/reply pair; one request may produce many events

For routing and rendering, the safest key order is:

1. `request_id`
2. `turn_signature`
3. `session_id`

## 6. Inbound Request Catalog

These request types are implemented in the current prototype.
Payload snippets below use the `data` shape produced by `Event.to_dict()` for
readability. In-process producers construct the corresponding typed payload class;
they do not put dictionaries on the bus.

### 6.0 `request.workspace.init`

Purpose:

- establish the orchestrator's workspace folder. This must be the first
  state-changing request; a read-only `request.orchestrator.status` is safe
  beforehand

Input:

```json
{
  "data": { "path": "/home/you/.aiix" }
}
```

Notes:

- the orchestrator starts uninitialized; every other request is rejected with
  `signal.error` (`code: NOT_INITIALIZED`) until this succeeds
- it creates `<path>/{temp,sessions,profiles,memories}` and loads its `core` config
  from `<path>/config.json` (which the user or frontend owns — the orchestrator only
  reads it), layered over the shipped defaults
- **on failure the orchestrator emits `signal.error` (`code: INIT_FAILED`) and
  stops**, so a frontend should treat that as a fatal startup error

Expected orchestrator flow:

- `signal.accepted`
- `signal.workspace.status` with `status: "ready"`, `root`, and the resolved `paths`

### 6.1 `request.orchestrator.status`

Purpose:

- summarize every runtime and module the orchestrator manages; no session needed

Input:

```json
{
  "data": {}
}
```

Expected orchestrator flow:

- `signal.accepted`
- `signal.orchestrator.status`

### 6.2 `request.session.create`

Purpose:

- create a new backend session

Input:

```json
{
  "data": {
    "title": "CLI Session",
    "workspace": "C:\\work\\repo",
    "session_config": {
      "provider": "openai",
      "model": "gpt-4.1-mini"
    }
  }
}
```

Notes:

- `title` is optional
- `workspace` is optional; reference frontends send their current working
  directory, which becomes the whole session's file/tool workspace
- `session_config` is optional
- if no config is provided, backend default config is used
- if `session_config.api_key` is provided, it is kept in memory and not persisted
- the backend also stores a generated `system` message with non-sensitive runtime environment context for the model
- this generated context is backend-owned and should not be rendered as a normal chat message
- the initial title sent here may be provisional
- the backend may rename the session later after first-turn triage by sending `signal.session.updated`
- every nested agent uses the session workspace; per-agent workspace overrides do
  not exist

Expected orchestrator flow:

- `signal.accepted`
- `signal.session.status` with `created`

### 6.2.1 `request.session.update_config`

Purpose:

- merge safe configuration values into an existing, idle session

Payload:

```json
{
  "session_config": {
    "model": "claude-sonnet-4-6"
  }
}
```

The event must carry the target `session_id`. If that session has an active run,
the orchestrator returns `signal.busy`; otherwise it emits `signal.accepted`
followed by `signal.session.updated`.

### 6.2.2 `request.session.list`

Purpose:

- list durable sessions for a frontend resume picker

Payload:

```json
{}
```

Expected orchestrator flow:

- `signal.accepted`
- `info.session.catalog`

The catalog is ordered by `updated_at`, newest first. Each summary contains
`session_id`, `title`, `status`, `updated_at`, visible `message_count`, and a
short latest-message `preview`. Frontends may also use `assistant_count` and
`latest_message_role` together with `last_turn_status` to distinguish sessions
whose turn ended before an assistant reply was saved. It never contains
system-message content, credentials, or full conversation history.

### 6.2.3 `request.session.resume`

Purpose:

- reactivate one durable session and retrieve the state needed to resume its
  frontend conversation

Payload:

```json
{
  "session_id": "sess_123"
}
```

The envelope carries the same `session_id`. A stale persisted active run is
marked interrupted before the session is reactivated.

Expected orchestrator flow:

- `signal.accepted`
- `info.session.resumed`

### 6.3 `request.run.message`

Purpose:

- send a user message into a session; start a turn when the agent is idle or queue
  an instruction when it is active

Input:

```json
{
  "session_id": "sess_123",
  "data": {
    "content": "what's my python version?"
  }
}
```

Notes:

- `content` must be a non-empty string
- `session_id` is required and must identify a session created beforehand
- the `RunMessage` payload contains only `content`; use
  `request.session.update_config` before the run to change session settings
- on the first message of a new or unclassified session, the backend may rename the session before the normal assistant response is produced
- the rename is delivered through `signal.session.updated`

Expected orchestrator flow:

- `signal.accepted`
- zero or more `signal.run.status`
- zero or more `signal.memory.integration` pairs (`started`, then `completed`)
- zero or more `signal.agent.inference`
- zero or more tool and `stream.chunk` events
- `info.run.response`

When the agent is already active, the request instead completes through:

- `signal.accepted`
- `signal.agent.instruction` with `queued`
- `signal.agent.instruction` with `applied` or `rejected`

The instruction request does not receive its own `info.run.response`.

#### 6.3.1 Background runtime inputs

Completed background work re-enters the session through this same request, not
through a private completion channel. A subagent or shell job calls the trusted
`RuntimeInputSink` with a `RuntimeInput` carrying only `session_id`, `role`,
`origin`, `content`, and a deterministic `info_id`. It never supplies source or
target runtime IDs: the orchestrator already knows which runtime submitted the
input and which Main Agent Runtime owns that session, so it derives the routing
itself. This is what prevents a model-authored runtime from spoofing a target.

Three policies govern any such event. They are deliberately expressed by the
mechanism that matches the message's *shape*, rather than by flags on a single
type:

| Event | Append | Infer | Deliver | Mechanism |
| --- | --- | --- | --- | --- |
| `start_subagent` / `start_shell_job` ack | yes | no | none | `ToolResult.yield_after_append` |
| subagent completion | yes | yes | UI | `RuntimeInput` → `request.run.message` |
| shell job completion | yes | yes | UI | `RuntimeInput` → `request.run.message` |
| status poll | yes | yes | caller | ordinary tool result |
| runtime lifecycle update | no | no | monitoring | `signal.runtime.updated` |

Start acknowledgements are tool results, so they must stay inside the provider's
call/result pairing; `yield_after_append` appends the result and ends the turn
without another inference. Completions are standalone messages, so they take the
ordinary request path and wake the agent exactly once.

There is deliberately no append-without-inference form for a standalone message.
Writing one into a live transcript means a direct session write racing the agent
runtime's own turn, which is the failure mode the runtime input plane exists to
avoid. A background runtime that has nothing worth waking the agent for simply
does not submit an input; monitoring-only state belongs on the signal plane.

Delivery of the resulting response is always to the UI. Routing a response back
to the requesting runtime has no receiver today, because a subagent has already
terminated by the time the parent answers.

#### 6.3.2 Idle handoff race

The orchestrator queues an instruction when the target runtime reports active
operations, and starts a fresh turn when it does not. That check is a TOCTOU: the
turn can finish between the check and delivery, closing the instruction mailbox.
Rejecting there would silently discard a background completion, so a failed
instruction delivery re-checks the runtime and falls through to start a new turn.
A runtime that is still active when re-checked has genuinely refused the
instruction — a full mailbox — and the request is rejected as normal.

### 6.4 `request.session.stop`

Purpose:

- stop or mark a session as stopped

Input:

```json
{
  "session_id": "sess_123",
  "data": {}
}
```

Expected orchestrator flow:

- `signal.accepted`
- `signal.session.status` with `stopped`

### 6.5 `request.run.stop`

Purpose:

- interrupt the active run for one session

Input:

```json
{
  "session_id": "sess_123",
  "data": {}
}
```

Expected orchestrator flow:

- the stop request receives `signal.accepted`
- the original run request receives `signal.run.status` with `interrupted`,
  followed by terminal `info.run.response` with `mode: "interrupted"`

### 6.6 `request.tool.confirm`

Purpose:

- resolve one confirmation-required tool call paused by the backend

Input data contains `signature`, `decision` (`approve` or `reject`), and an
optional `message`. The request must carry the owning `session_id`. A valid reply
receives `signal.accepted`; unknown, already-resolved, and invalid replies receive
`signal.error` with `UNKNOWN_TOOL_CONFIRMATION`, `STALE_TOOL_CONFIRMATION`, or
`INVALID_DECISION` respectively.

The broker persists the interaction before `signal.tool.call_requested` is
exposed. The run emits `signal.run.status(waiting_instruction)` while its worker
waits and returns to `running` after a reply. Cancellation rejects and wakes the
waiter. Frontend-local command confirmation IDs are unrelated to this signature.

### 6.7 `request.secret.set`

Purpose:

- store (or clear) a model-provider API key in the backend in-memory secret store

Input:

```json
{
  "data": {
    "value": "sk-...",
    "secret_name": "openai_api_key"
  }
}
```

Notes:

- `value` is the raw key. A missing, empty, or whitespace-only `value` clears the key.
- `secret_name` is optional; it defaults to `openai_api_key`.
- the key is held in process memory only and is never persisted or written to logs.

Expected orchestrator flow:

- `signal.accepted`
- `signal.secret.status`

### 6.8 `request.secret.status`

Purpose:

- report whether a key is available, adopting one from the backend environment if
  the store is empty (for example `OPENAI_API_KEY` for `openai_api_key` or
  `ANTHROPIC_API_KEY` for `claude_api_key`)

Input:

```json
{
  "data": {
    "secret_name": "openai_api_key"
  }
}
```

Notes:

- `secret_name` is optional; it defaults to `openai_api_key`.
- if no key is set, the backend tries to load one from a known environment variable
  before reporting; it never returns the raw value either way.

Expected orchestrator flow:

- `signal.accepted`
- `signal.secret.status`

### 6.8.1 `request.cost.today`

Purpose:

- report today's (UTC) organization spend from each provider's admin cost API, for
  `/cost.today`

Input: no payload fields. `session_id` is optional; the report is not session-scoped.

Notes:

- the backend reads `openai_admin_api_key` (`OPENAI_ADMIN_KEY`) and
  `claude_admin_api_key` (`ANTHROPIC_ADMIN_KEY`) from its in-memory store, adopting
  the environment variable when the store is empty. Regular API keys cannot read
  organization cost.
- `GatewayClient.cost_today()` first sends `request.secret.set` for each admin key it
  finds in the OS vault, on the same ordinary plane, so the backend holds them before
  the query runs.
- the provider calls run off the dispatch thread; the handshake is sent immediately.
- a provider with no admin key or a failed query is reported in the result, not as a
  request error.

Expected orchestrator flow:

- `signal.accepted`
- `info.cost.report` (final)

### 6.9 `shell_execution.tool.exec` (internal addressed package)

Status:

- internal orchestration↔runtime contract, **not** part of the external
  frontend-facing surface

The agent runtime does not execute tools itself. When the model calls a tool, it
sends a signed receiver-owned `TOOL_EXEC` `PortPackage` through its addressed
capability port and waits for the result. Trusted `ToolDefinition.runtime_kind`
metadata selects the process-wide `ShellExecutionRuntime` or isolated
`InternetAccessRuntime`; the model cannot select that route through arguments. The
target runtime owns and supervises the transient operation worker and returns the
result under the same signature.

A frontend never produces this message. It normally does not consume it either,
although a development trace may echo the request onto the output plane when
`core.stream_activity` is enabled. It is documented here because it is part of
the same event contract.

Data:

- `signature` — the caller-generated signature correlating request and result
- `source_runtime_id` — the persistent runtime that generated the signature
- `tool_name`, `arguments`
- `stream_id` — the stdout/stderr stream this exec will produce

Shell execution remains inside this signed tool flow. `shell_command` defaults to
`mode: "foreground"`, where the shared runtime keeps the request open and streams
chunks until the supervisor writes one terminal result. With `mode: "job"`, the
tool result returns immediately with the originating request `signature`. Later
signed calls to `shell_job_status`, `shell_job_wait`, `shell_job_read`, or
`shell_job_cancel` operate on that signature through the same shared runtime. Jobs
have no runtime ID, runtime record, or per-job port. Their `session_id` is ownership
and recovery-routing metadata, not identity. Full output is retained under the
session-local `sessions/<session_id>/temp/<signature>` spool until the configured terminal-artifact
retention policy prunes it; tool results contain concise status projections,
bounded nonempty tails, or explicitly paged content. Internal manifests are not
copied into model context.
`shell_job_cancel` waits a bounded grace period for a confirmed outcome and
uses an operation-specific response: `result` is `success` or `failed`, while
`output` contains `signature` and a concise `content` value (`terminated`,
`terminated_already`, `finished_already`, or a failure reason). It does not report
a stale `running` snapshot as successful cancellation.

### 6.10 `request.runtime.*` (frontend runtime control)

The shared CLI/TUI runtime command family maps to typed, non-blocking frontend
requests:

- `request.runtime.list` with `Empty`
- `request.runtime.status` with `RuntimeStatusRequest(runtime_id)`
- `request.runtime.cancel` with
  `RuntimeCancelRequest(runtime_id, reason, terminate)`
- `request.runtime.instruction` with
  `RuntimeInstructionRequest(runtime_id, content)`
- `request.runtime.subscribe` with
  `RuntimeSubscribeRequest(runtime_id, enabled)`; a missing `runtime_id` means the
  whole active session

All targets are resolved through `RuntimeRouter`, which rejects unknown and
cross-session identities. Status can resolve either a live wrapper snapshot or a
durable terminal `RuntimeRecord`. Runtime cancel uses the emergency plane; the
frontend command defaults `terminate` to false so current work is cancelled while
session-lifetime agent/tool hosts remain available. Frontend instructions are
supported only by the main Agent Runtime and are applied at its safe checkpoints.

Successful requests preserve the standard first-reply rule:

- list: `signal.accepted`, then `info.runtime.catalog`
- status: `signal.accepted`, then `info.runtime.status`
- cancel: `signal.accepted`, then `signal.runtime.control`
- instruction: `signal.accepted`, then `signal.runtime.control` = `queued`, later
  `applied` or `rejected`
- subscribe: `signal.accepted`, then `signal.runtime.subscription`

Invalid payloads, unknown sessions/runtimes, unsupported instruction targets, and
cross-session requests receive only `signal.error` as their first reply.

## 7. Outbound Event Catalog

### 7.1 `signal.accepted`

Meaning:

- backend accepted the request and will continue processing it

Data:

- `request_type`
- `status`
- `summary`

Example:

```json
{
  "type": "signal.accepted",
  "data": {
    "request_type": "request.run.message",
    "status": "accepted",
    "summary": "Run accepted."
  }
}
```

### 7.2 `signal.error`

Meaning:

- backend rejected the request or encountered a request-scoped failure

Data:

- `request_type`
- `status`
- `code`
- `message`
- `recoverable`

Frontend behavior:

- show the error to the user
- do not assume the backend process is dead
- if `recoverable` is true, the frontend may allow retry or continue interaction

### 7.2.1 `signal.busy` — **REMOVED**

> **Superseded.** There is no `signal.busy` type. Refusal is a `signal.accepted`
> carrying `status: "busy"` (with `active_signature` when a run is in progress), and
> it is marked `final` because nothing follows it. Modelling a refusal as its own type
> made every consumer learn two shapes for one thing — the handshake. See `G10` in
> `refactor.md` and the "Outbound events say whether they close a request" section of
> `updates.md`. The description below is kept for the wire history only.

Meaning:

- the requested operation cannot be admitted, for example because a direct core
  tool call currently owns an incompatible session operation

This is a first-reply signal, alongside `signal.accepted` and `signal.error`. The
backend returns exactly one first reply for every request. An active agent no
longer produces `signal.busy`; it accepts the message as an instruction.

Data:

- `request_type`
- `status` — `busy`
- `summary`
- optional `active_signature` — the signed turn currently holding the session

Frontend behavior:

- do not treat this as a backend failure
- keep the rejected operation available for retry

Example:

```json
{
  "type": "signal.busy",
  "session_id": "sess_123",
  "data": {
    "request_type": "request.core.tool_call.shell_command",
    "status": "busy",
    "summary": "The session has an incompatible active operation.",
    "active_signature": "req_turn_123"
  }
}
```

### 7.2.2 Emergency control (`request.run.stop`)

`request.run.stop` is an **emergency-plane** request. The frontend puts it on the
IO emergency plane, and the orchestrator's dispatch loop drains emergency ahead of
any queued normal input on every tick. This gives interrupts a preemptive ordering
guarantee: a stop is serviced before messages already queued behind it.

When a stop lands during an active run, the orchestrator cancels that run's
cancellation token, which both unwinds the run loop at its next safe checkpoint and
kills any live shell subprocess the run started (its watchdog watches the same
token). The run ends with `signal.run.status` = `interrupted` followed by
`info.run.response` with `mode: "interrupted"` (§7.6).

### 7.3 `signal.orchestrator.status`

Meaning:

- the orchestrator status summary; closes `request.orchestrator.status`

Data:

```json
{
  "status": "idle | active | error",
  "workspace": "/home/you/.aiix",
  "runtimes": [
    {
      "runtime_id": "runtime_agent_...",
      "runtime_kind": "agent",
      "session_id": "sess_...",
      "parent_runtime_id": null,
      "signature": null,
      "status": "idle | active | error | lost | terminated | finished",
      "created_at": "...",
      "updated_at": "...",
      "worker_alive": false,
      "active_operations": 0,
      "pending_instructions": 0,
      "pending_requests": 0
    }
  ],
  "modules": [{ "module_id": "workflow", "status": "idle | error", "message": "" }],
  "scheduler": {
    "active_runtimes": 2,
    "active_operations": 0,
    "active_shell_jobs": 0,
    "waiting_admissions": 0
  },
  "retention_errors": []
}
```

`status` is `error` when any live runtime or loaded module is in error, else `active`
when any runtime is handling work, else `idle`. Before `request.workspace.init` it is
`idle` with an empty `workspace` and nothing else. A runtime's own status is one of
`idle`, `active`, `error`, `lost`; the summary shows `terminated` (the orchestrator
stopped it) or `finished` (a one-shot runtime completed) in place of `lost` when the
end is accounted for.

### 7.3.1 `signal.secret.status`

Meaning:

- reports whether a named secret (API key) is available after a
  `request.secret.set` or `request.secret.status`

Data:

- `secret_name`
- `is_set`
- `masked` — a masked view of the key (trailing characters only), or `null` when
  no key is set

The raw secret value is never included. A frontend should render only the masked
form.

Example:

```json
{
  "type": "signal.secret.status",
  "data": {
    "secret_name": "openai_api_key",
    "is_set": true,
    "masked": "********************1234"
  }
}
```

### 7.3.2 `info.cost.report`

Meaning:

- organization spend per provider for one UTC day, closing `request.cost.today`

Data:

- `date` — the UTC day, `YYYY-MM-DD`
- `providers` — one entry per provider (`openai`, `anthropic`):
  - `provider`
  - `status` — `ok`, `missing_key`, or `error`
  - `amount_usd` — the day's billed spend so far, when `ok`
  - `message` — why it is missing or failed; never contains a credential

This is the provider's billed spend for the whole organization (every key, project,
and user), so it differs from `conversation_status`, which is a local estimate for
one agent. Today's bucket is still filling and can lag recent calls.

Example:

```json
{
  "type": "info.cost.report",
  "data": {
    "date": "2026-11-07",
    "providers": [
      {"provider": "openai", "status": "ok", "amount_usd": 1.75, "message": ""},
      {
        "provider": "anthropic",
        "status": "missing_key",
        "amount_usd": null,
        "message": "Set the 'claude_admin_api_key' admin key to query organization cost."
      }
    ]
  }
}
```

### 7.4 `signal.session.status`

Meaning:

- session lifecycle update

Current values used by prototype:

- `created`
- `stopped`

### 7.5 `signal.run.status`

Meaning:

- run lifecycle update

Data:

- `runtime_id`
- `status`

Current values used by prototype:

- `running`
- `waiting`
- `waiting_instruction`
- `completed`
- `interrupted`

Frontend guidance:

- treat unknown status values as displayable but non-breaking

### 7.5.1 `signal.session.updated`

Meaning:

- backend-owned session metadata changed after the session was created

Current prototype use:

- first-turn triage updates the session title
- first-turn triage sets the session agent area
- completed or failed turns may update agent-owned conversation status metadata

Data:

- `title`
- `title_source`
- optional `agent_area`
- optional `session_metadata`

Current `session_metadata` content used by the prototype:

- optional `conversation_status`

Current `conversation_status` fields:

- `provider`
- `model`
- `total_model_calls`
- `total_input_tokens`
- `total_cached_input_tokens`
- `total_output_tokens`
- `total_tokens`
- `total_estimated_cost_usd`
- `last_round_tokens`
- `last_round_estimated_cost_usd`
- `context_tokens`
- `context_window_tokens`
- `last_turn_status`
- `updated_at`

Frontend guidance:

- update the visible session title when this event arrives
- treat this as the backend authority for the session name
- replace any provisional title already shown for that `session_id`
- do not create a new session entry when this event arrives; it is an update to the existing session
- optionally show the selected agent area in frontend chrome or session details
- if `session_metadata.conversation_status` is present, treat it as the latest backend-owned conversation status snapshot for that session
- the frontend may show token totals and estimated spend from this block
- `total_estimated_cost_usd` is the cumulative estimate for this agent record based
  on API usage and bundled model pricing; it is not a billing-dashboard source of
  truth and does not include sibling/subagent records
- `last_round_tokens` and `last_round_estimated_cost_usd` cover the latest round: from
  one user input up to the next. A run started by user input resets them; an
  inbox-only run (a yielded child or detached job reporting back) adds to them
- `context_tokens` is the realized context: the prompt size the provider reported
  for this agent's last model call (Anthropic `input_tokens` +
  `cache_creation_input_tokens` + `cache_read_input_tokens`; OpenAI prompt/input
  tokens, cached included). It is measured after adapter translation, so it counts
  the system prompt, tool definitions, and, for a topic-engine session, only the
  active topic's thread. `null` until the first call; a run with no model call
  keeps the previous value
- `context_window_tokens` is that call's model limit from the `core.models`
  catalog's `context_window`, or `null` when the catalog does not size the model

Example:

```json
{
  "type": "signal.session.updated",
  "session_id": "sess_123",
  "data": {
    "title": "Check Python Version on Windows",
    "title_source": "triage",
    "agent_area": "software_engineering",
    "session_metadata": {
      "conversation_status": {
        "provider": "openai",
        "model": "gpt-4.1-mini",
        "total_model_calls": 2,
        "total_input_tokens": 26,
        "total_cached_input_tokens": 0,
        "total_output_tokens": 13,
        "total_tokens": 39,
        "total_estimated_cost_usd": 0.0000312,
        "last_round_tokens": 39,
        "last_round_estimated_cost_usd": 0.0000312,
        "context_tokens": 26,
        "context_window_tokens": 1047576,
        "last_turn_status": "completed",
        "updated_at": "2026-07-13T23:08:51.878130Z"
      }
    }
  }
}
```

### 7.5.2 `info.session.catalog`

Meaning:

- newest-first durable session summaries returned for `request.session.list`

Data:

- `sessions` — an ordered array of summary objects with `session_id`, `title`,
  `status`, `updated_at`, `message_count`, `assistant_count`,
  `latest_message_role`, `last_turn_status`, and `preview`

### 7.5.3 `info.session.resumed`

Meaning:

- durable session state returned for `request.session.resume`

Data:

- `title`
- `status`
- `updated_at`
- `main_runtime_id`
- `agents` — compact ID-keyed durable agent records; the key supplies `runtime_id`,
  child records carry `profile`, and derived workspace/adapter/credential fields are
  absent
- `session_config`
- `session_metadata`
- `messages` — ordered visible `user` and `assistant` messages

Terminal outcome rendering is reconstructed from each agent's transcript and
compact `metadata.conversation_status` summary. Active lifecycle is never loaded
from the session payload; it belongs to the live RuntimeObject.

Backend-only system messages remain stored and continue to participate in model
context, but are intentionally omitted from this frontend history payload.
Transient stream chunks are presentation events and are not part of the durable
resume payload.

### 7.6 `info.run.response`

Meaning:

- final assistant response for the request

Data:

- `mode`
- `content`

Current values:

- `mode: "final"` — the completed assistant answer for the turn
- `mode: "interrupted"` — the turn was stopped by `request.run.stop`; `content`
  holds whatever partial text exists (often empty)

A frontend should treat `final` as the user-facing assistant message for the turn.
It should treat `interrupted` as the terminal event for a stopped
`request.run.message` so the turn does not appear to hang; the preceding
`signal.run.status` = `interrupted` carries the same news.

### 7.7 `signal.agent.inference`

Meaning:

- indicates one agent reasoning pass around the model call

Data:

- `runtime_id`
- `phase`
- optional `outcome`
- optional `context_tokens` and `context_window` on `done`: the provider-reported
  prompt size of this call and the model's limit (when the catalog knows it), the
  same measurement `conversation_status.context_tokens` stores at the round's end.
  The TUI uses the main agent's to keep the context figure live mid-round

Current values used by CLI formatting:

- `phase: "start"`
- `phase: "done"`

This is mainly useful for progress display or debugging.

### 7.7.0 `signal.memory.integration`

Meaning:

- lessons that finished subagents learned are being filed into memory, in the
  main agent's loop right before its next model call; non-final progress within
  the run's request

Data:

- `runtime_id` — the main-agent runtime doing the filing
- `status` — `started`, `completed`, or `timed_out` (filing carries on in the
  background past the main agent's wait)
- `lessons` — how many pending lessons are being filed
- `stored` — how many memory items were written (with `completed`)

Frontends show a glowing "learnt some lessons and integrating them into
memory..." line on `started` and replace it with a green "Memory integration
done." on `completed`.

### 7.7.1 `signal.agent.instruction`

Meaning:

- reports the lifecycle of a user message accepted as an instruction while the
  session-lifetime agent runtime is already active

Data:

- `runtime_id` — the target main-agent runtime
- `status` — `queued`, `applied`, or `rejected`

`queued` is progress. `applied` and `rejected` are terminal for that instruction's
frontend `request_id`. The active turn keeps its original request correlation and
eventually emits its own `info.run.response`.

### 7.7.2 `info.agent.message`

Meaning:

- carries nonempty assistant content returned in the same inference response as
  one or more tool calls

Data:

- `runtime_id`
- `info_id` — the persisted assistant-message identity
- `content`

The runtime emits this event exactly once for the assistant message and before
any associated `signal.tool.call_requested` or `signal.tool.started` event. It is
not terminal for the turn; the later `info.run.response` remains the final answer.
Frontends render main-agent content as an assistant message and may render
subagent content as nested progress.

### 7.8 `signal.tool.call_requested`

Meaning:

- the model decided to call a tool

Data:

- `runtime_id`
- `signature`
- `tool_name`
- `arguments`
- `requires_confirmation`
- optional `confirmation_options`

Frontend guidance:

- show tool name and arguments in an inspectable way
- if `requires_confirmation` is `false`, the frontend does not need to reply
- if `requires_confirmation` becomes `true` in a future version, the frontend
  should pause user-facing progress and gather a decision

### 7.9 `signal.tool.started`

Meaning:

- backend started executing the tool

Data:

- `runtime_id`
- `signature`
- `tool_name`
- optional `stream_id`

### 7.10 `signal.tool.completed`

Meaning:

- tool execution finished

Data:

- `runtime_id`
- `signature`
- `tool_name`
- `return_code`
- optional `result_status` copied from a structured tool result's `status` field
- optional `stream_id`

### 7.11 `signal.tool.failed`

Meaning:

- tool execution failed

Data:

- `runtime_id`
- `signature`
- `tool_name`
- `error`
- optional `stream_id`

### 7.12 `signal.shell_job.started` / `signal.shell_job.completed`

Meaning:

- a detached `shell_command` was admitted, or its supervisor later reached a
  terminal state

Data:

- `signature` — both the originating tool-call signature and durable job ID
- completed only: `status`

A detached start replaces the normal successful `signal.tool.completed` projection.
Frontends render `Started the job <signature>` and `Job <signature> is done.` with
orange status text and the normal `terminal>` prefix color. Only foreground shell
commands render the ordinary `Success` line.

### 7.13 `signal.subagent.started` / `signal.subagent.completed` / `signal.subagent.failed`

Meaning:

- the main agent delegated work to a nested agent with an isolated transcript

The delegated agent uses the parent's `session_id` and has its own `runtime_id`.
Normal run, inference, tool, and stream payloads carry `runtime_id`; bracket events
have `source: "subagent"`. The same one-shot `subagent_runtime_id` keys its agent
record and lifecycle record; the terminal lifecycle record remains after the live
runtime wrapper is removed.

Data (started):

- `subagent_area`
- `subagent_runtime_id`
- optional `task_name`
- `parent_turn_signature`
- `parent_tool_signature`
- optional `task`

Data (completed):

- `subagent_area`, `subagent_runtime_id`, `parent_turn_signature`,
  `parent_tool_signature`
- `tool_calls`
- `reference_count`
- `confidence`

Data (failed):

- `subagent_area`, `subagent_runtime_id`, `parent_turn_signature`,
  `parent_tool_signature`
- `error`

Frontend guidance:

- group and indent events whose payload `runtime_id` matches the bracket's `subagent_runtime_id`, under the delegating `parent_tool_signature`
- treat subagent activity as nested tool/progress display, never as assistant chat text
- the subagent's critical steps and result reach the user only through the major agent's final `info.run.response`; intermediate subagent tool output is informational

### 7.13 Runtime status, control, and observer events

`info.runtime.catalog` contains a typed tuple of `RuntimeState` values for the
active session. `info.runtime.status` contains one `RuntimeState`. Each state has:

- `runtime_id`, `runtime_kind`, `session_id`
- `parent_runtime_id` and `signature` when applicable
- `status`, `created_at`, and `updated_at`
- live-only `worker_alive`, `active_operations`, `pending_instructions`, and
  `pending_requests` (durable-only records report no live worker and zero counts)

`signal.runtime.control` reports `action`, `runtime_id`, lifecycle/control
`status`, whether the action was `accepted`, and a short message. Agent
instruction controls emit `queued` and later
`applied` or `rejected` with the same request correlation.

`signal.runtime.subscription` confirms whether one runtime or the whole session
is now watched. Once enabled, subsequent live changes are projected as
`signal.runtime.updated` containing a `RuntimeState`. These observer events have
`session_id` but no `request_id`: they are continuing notifications, not replies
to the subscription request. Watching is in-memory and opt-in; it is cleared by
frontend/orchestrator shutdown and does not change runtime persistence.

## 8. Stream Events

Tool stdout/stderr are `EventType.STREAM_CHUNK` events on the output plane. Their
typed `StreamChunk` payload contains:

- `runtime_id`
- `stream_id`
- `signature`
- `channel`
- `content`

Envelope correlation supplies `request_id`, `session_id`, and `turn_signature`. Current
`channel` values are:

- `stdout`
- `stderr`

The in-process output queue preserves arrival order, so the event has no sequence
field. A wire bridge may add a transport-local sequence number when its delivery
semantics require reordering.

Frontend guidance:

- correlate stream chunks by envelope `request_id` and payload `signature`
- render stream output separately from assistant chat bubbles
- do not treat stream chunks as assistant text

Recommended rendering:

- debug / inspector views may show full stdout and stderr
- normal chat mode may summarize completed tool execution instead of printing every chunk

## 9. Request Lifecycle

For each frontend action:

1. create a new `request_id`
2. submit one typed `request.*` event to the appropriate inbound plane
3. wait for `signal.accepted` or `signal.error`
4. if accepted, keep listening for correlated `signal.*`, `info.*`, and stream
   events
5. complete the operation when its terminal event or internal completion arrives

For `request.tool.exec`, the source runtime plans and awaits a transient request
under its caller-generated `signature`. The orchestrator routes the result back to
that runtime's `RuntimeRequestController`; observable tool lifecycle and stream
events remain correlated by the parent frontend `request_id`.

For a frontend `request.run.message`, the terminal condition today is:

- receipt of `info.run.response` (with `mode` `final` or `interrupted`)
- or receipt of terminal `signal.agent.instruction` (`applied` or `rejected`)
- or receipt of `signal.error`
- or receipt of `signal.busy` for an incompatible non-agent operation

## 10. Typical Frontend Chat Flow

Example for one tool-using run:

1. frontend sends `request.run.message`
2. orchestrator sends `signal.accepted`
3. if this is the first message for a new or unclassified session, the
   orchestrator may send `signal.session.updated`
4. frontend replaces the provisional session title with the new title
5. orchestrator sends `signal.run.status` with `running`
6. orchestrator sends `signal.agent.inference` with `start`
7. orchestrator sends `signal.agent.inference` with `done`
8. orchestrator sends `signal.tool.call_requested`
9. runtime emits internal `request.tool.exec`; orchestrator dispatches it
10. orchestrator sends `signal.tool.started`
11. orchestrator sends zero or more `stream.chunk` events
12. orchestrator sends `signal.tool.completed`
13. orchestrator sends `signal.agent.inference` with `start`
14. orchestrator sends `signal.agent.inference` with `done`
15. orchestrator sends `signal.run.status` with `completed`
16. orchestrator sends `info.run.response`

## 11. Session Config Contract

The frontend may pass `session_config` in:

- `request.session.create`
- `request.session.update_config`

Current safe fields the backend understands:

- `model`
- `credential_name` (resolved authoritatively from the selected model catalog
  entry)
- `agent_area`
- `user_system_prompt`
- `enable_memory`
- `max_iterations`
- `api_key`

Notes:

- `api_key` is special
- it is used to seed the in-memory secret store
- it is not meant to be persisted in storage
- later requests may reuse a configured `secret_name`
- `agent_area` is backend-owned for normal triage flows and selects a validated
  working-area prompt from the canonical area registry
- `user_system_prompt` is optional user-provided text injected after the area and
  behavior guide and before tool-call instructions
- `enable_memory` defaults to on and gates memory capture and recall for the
  session; the memory store itself is shared by every session

If `session_config` is omitted at session creation, the backend uses the
workspace's resolved `core.agent` defaults. `request.run.message` never carries
session configuration.

## 12. Frontend Rendering Guidance

A frontend should separate these display classes:

- user chat message
- assistant chat message
- backend-generated system context
- backend progress/status
- tool activity
- tool stdout/stderr inspector output
- request error

Recommended behaviors:

- filter or hide backend-generated `system` messages from normal chat history
- render `info.run.response` as assistant text
- render `signal.run.status` and `signal.agent.inference` as progress state, not as assistant text
- render `signal.tool.*` as system/tool activity, not as assistant text
- render stream output in a tool log or expandable inspector
- ignore unknown message types safely and log them for inspection

## 13. Contract Evolution Rules

This contract is still prototype-level. Consumers should assume the following may
evolve:

- additional event types
- richer run statuses
- approval-required tool flow
- partial assistant streaming
- external transports and their bridge metadata

The safest integration approach is:

- construct and validate the payload class associated with each `EventType`
- keep enum/payload dispatch exhaustive in trusted in-process code
- make wire bridges forward-compatible with unknown serialized event types or
  payload fields
- route by `request_id`, `session_id`, and `turn_signature`
- keep transport parsing separate from rendering logic

## 14. Current Gaps

The remaining contract-level product extensions are broader authenticated
multi-client coordination and a future out-of-process wire adapter. Interactive
tool confirmation, `waiting_instruction`, and minimal recovery milestones are
implemented.

Now available (previously listed as gaps):

- mid-run `request.run.stop`: the backend loop is concurrent, so a run can be
  interrupted while it is still executing (see §2.1)
- second-message instruction routing for an active Agent Runtime

Frontends resolve `signal.tool.call_requested` entries whose
`requires_confirmation` flag is true through `request.tool.confirm`.

## 15. Minimal Direct-Adapter Wiring Checklist

This checklist is for a frontend that chooses not to compose `aiix_interface`. A
wrapper that adopts the module delegates request construction, correlation, and
frontend-side run state to `GatewayClient`, then handles the directives described
in §2.2.

- drive the shared `EventBus` conduit: put requests on the input plane, put
  `request.run.stop` on the emergency plane, drain the output plane (§3). A
  separate-process frontend first bridges this conduit over a wire.
- set `source: "frontend"` on every request you send (§4.1)
- construct typed `Event` objects with the payload class required by `EventType`;
  serialize only inside a separate-process transport bridge
- correlate everything by `request_id`
- track `session_id` after `request.session.create`
- update the existing session title when `signal.session.updated` arrives
- treat `info.run.response` as the final assistant message for a turn
- render tool lifecycle and stream output separately from assistant chat
- handle `signal.error` as a request-scoped failure
- handle `signal.busy` as a soft admission rejection for an incompatible
  operation, not a backend failure
- treat terminal `signal.agent.instruction` as completion of a message accepted
  while the Agent Runtime was already active
- keep the composer live during a run; `request.run.stop` can interrupt it and
  independent requests (status, secrets) are answered in parallel
- answer confirmation-required tool calls by signature; never reuse a
  frontend-local continuation ID
