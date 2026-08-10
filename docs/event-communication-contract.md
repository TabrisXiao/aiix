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
- later, sending tool confirmation responses when confirmation is implemented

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

- **Busy sessions.** A session runs at most one turn at a time. If a frontend
  sends a second `request.run.message` for a session whose run is still active,
  the orchestrator replies with `signal.busy` (see §7.2.1) instead of
  `signal.accepted`.
  The first run keeps going, untouched.
- **Interrupts land mid-run.** `request.run.stop` is sent on the **emergency
  plane** (§7.2.2) and is serviced ahead of any queued input while the run is still
  executing. The active run unwinds cooperatively — and any live shell subprocess
  is killed — ending with `signal.run.status` = `interrupted`.
- **Independent requests run in parallel.** Requests that do not target the busy
  session's run — `request.backend.status_check`, `request.secret.*`,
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
- `confirm` — present `data.confirmation`, then call
  `resolve_confirmation(id, accepted)`

The confirmation ID is an opaque, one-time handle for the exact deferred local
command. It is needed so asynchronous frontends cannot approve the wrong pending
operation. It never contains secret values. This ID is not a backend `request_id`
or `tool_call_id`, and must not be sent through `request.tool.confirm`.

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
    run_id: str | None = None
```

Required fields:

- `type` — a member of the closed `EventType` enum
- `source` — the producing subsystem
- `payload` — the typed payload dataclass matched to `type`

Optional correlation fields:

- `request_id`
- `session_id`
- `run_id`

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

- one frontend action or internal runtime request creates one new `request_id`
- all resulting events reuse that `request_id`
- session-scoped work also carries `session_id`
- run-scoped work also carries `run_id`
- `ToolExec.exec_id` additionally correlates the runtime's blocking internal tool
  request with its execution result
- do not assume a simple request/reply pair; one request may produce many events

For routing and rendering, the safest key order is:

1. `request_id`
2. `run_id`
3. `session_id`

## 6. Inbound Request Catalog

These request types are implemented in the current prototype.
Payload snippets below use the `data` shape produced by `Event.to_dict()` for
readability. In-process producers construct the corresponding typed payload class;
they do not put dictionaries on the bus.

### 6.0 `request.workspace.init`

Purpose:

- establish the orchestrator's workspace folder. This must be the first
  state-changing request; a read-only `request.backend.status_check` is safe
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

### 6.1 `request.backend.status_check`

Purpose:

- verify that the backend process is alive and ready

Input:

```json
{
  "data": {}
}
```

Expected orchestrator flow:

- `signal.accepted`
- `signal.backend.status`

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
  directory, which becomes the main agent's file/tool workspace
- `session_config` is optional
- if no config is provided, backend default config is used
- if `session_config.api_key` is provided, it is kept in memory and not persisted
- the backend also stores a generated `system` message with non-sensitive runtime environment context for the model
- this generated context is backend-owned and should not be rendered as a normal chat message
- the initial title sent here may be provisional
- the backend may rename the session later after first-turn triage by sending `signal.session.updated`
- nested agents inherit their parent agent's workspace unless an explicit
  per-agent workspace overrides it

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
`latest_message_role` together with `last_run_status` to distinguish sessions
whose run ended before an assistant reply was saved. It never contains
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

- send a user message into a session and start one run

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
- zero or more `signal.agent.inference`
- zero or more tool and `stream.chunk` events
- `info.run.response`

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

Status:

- designed, but not implemented yet in the current backend

Current backend behavior:

- returns `signal.error` with code `NOT_IMPLEMENTED`

Frontends should not depend on this flow yet.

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

### 6.9 `request.tool.exec` (internal: runtime → orchestrator)

Status:

- internal orchestration↔runtime contract, **not** part of the external
  frontend-facing surface

The runtime does not execute side-effecting tools itself. When the model calls a
tool, the runtime raises a `request.tool.exec` onto the IO **input plane** with
`source: "agent_runtime"` and blocks for the result; the orchestrator runs the tool
on an executor thread, streams its stdout/stderr on the output plane, and returns
the result to the waiting run. This inversion is what lets the orchestrator hold the
kill handle for a running shell command (§7.2.2).

A frontend never produces this message. It normally does not consume it either,
although a development trace may echo the request onto the output plane when
`core.stream_activity` is enabled. It is documented here because it is part of
the same event contract.

Data:

- `exec_id` — correlates the exec request with its result
- `tool_call_id`, `tool_name`, `arguments`
- `stream_id` — the stdout/stderr stream this exec will produce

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

### 7.2.1 `signal.busy`

Meaning:

- the target session already has an active run, so the new `request.run.message`
  was not started

This is a first-reply signal, alongside `signal.accepted` and `signal.error`. The
backend returns exactly one of the three for a `request.run.message`.

Data:

- `request_type`
- `status` — `busy`
- `summary`
- optional `active_run_id` — the run that is currently holding the session

Frontend behavior:

- do not treat this as an error; the previous run is still healthy and streaming
- surface a brief "still working…" hint and keep the user's text so they can
  resend once the active run finishes, or send `request.run.stop` to interrupt it

Example:

```json
{
  "type": "signal.busy",
  "session_id": "sess_123",
  "data": {
    "request_type": "request.run.message",
    "status": "busy",
    "summary": "The session is busy with an active run.",
    "active_run_id": "run_123"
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

### 7.3 `signal.backend.status`

Meaning:

- backend readiness state after a status check

Current values:

- `uninitialized`
- `ready`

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

- `agent_id`
- `status`

Current values used by prototype:

- `running`
- `waiting`
- `completed`
- `interrupted`

Planned later:

- `waiting_instruction`

Frontend guidance:

- treat unknown status values as displayable but non-breaking

### 7.5.1 `signal.session.updated`

Meaning:

- backend-owned session metadata changed after the session was created

Current prototype use:

- first-turn triage updates the session title
- first-turn triage sets the session agent category and instruction chain
- completed or failed runs may update session-owned conversation status metadata

Data:

- `title`
- `title_source`
- optional `agent_category`
- optional `instruction_names`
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
- `estimated_cost_usd`
- `last_run_id`
- `last_run_status`
- `last_run_model_calls`
- `last_run_tool_calls`
- `last_run_input_tokens`
- `last_run_cached_input_tokens`
- `last_run_output_tokens`
- `last_run_total_tokens`
- `last_run_estimated_cost_usd`
- `updated_at`

Frontend guidance:

- update the visible session title when this event arrives
- treat this as the backend authority for the session name
- replace any provisional title already shown for that `session_id`
- do not create a new session entry when this event arrives; it is an update to the existing session
- optionally show the selected agent category in frontend chrome or session details
- if `session_metadata.conversation_status` is present, treat it as the latest backend-owned conversation status snapshot for that session
- the frontend may show token totals and estimated spend from this block
- `estimated_cost_usd` is an in-app estimate based on API usage and bundled model pricing, not the billing dashboard source of truth

Example:

```json
{
  "type": "signal.session.updated",
  "session_id": "sess_123",
  "data": {
    "title": "Check Python Version on Windows",
    "title_source": "triage",
    "agent_category": "coding_assistant",
    "instruction_names": ["core_identity", "reasoning_loop", "coding_assistant"],
    "session_metadata": {
      "conversation_status": {
        "provider": "openai",
        "model": "gpt-4.1-mini",
        "total_model_calls": 2,
        "total_input_tokens": 26,
        "total_cached_input_tokens": 0,
        "total_output_tokens": 13,
        "total_tokens": 39,
        "estimated_cost_usd": 0.0000312,
        "last_run_id": "run_123",
        "last_run_status": "completed",
        "last_run_model_calls": 2,
        "last_run_tool_calls": 1,
        "last_run_input_tokens": 26,
        "last_run_cached_input_tokens": 0,
        "last_run_output_tokens": 13,
        "last_run_total_tokens": 39,
        "last_run_estimated_cost_usd": 0.0000312,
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
  `latest_message_role`, `last_run_status`, and `preview`

### 7.5.3 `info.session.resumed`

Meaning:

- durable session state returned for `request.session.resume`

Data:

- `title`
- `status`
- `updated_at`
- `main_agent_id`
- `agents` — complete ID-keyed durable agent records
- `session_config`
- `session_metadata`
- `messages` — ordered visible `user` and `assistant` messages
- `runs` — ordered durable run records, used to reconstruct terminal outcomes
  such as `interrupted` and `failed`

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

- `agent_id`
- `phase`
- optional `outcome`

Current values used by CLI formatting:

- `phase: "start"`
- `phase: "done"`

This is mainly useful for progress display or debugging.

### 7.8 `signal.tool.call_requested`

Meaning:

- the model decided to call a tool

Data:

- `agent_id`
- `tool_call_id`
- `tool_name`
- `arguments`
- `requires_confirmation`
- optional `agent_message`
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

- `agent_id`
- `tool_call_id`
- `tool_name`
- optional `stream_id`

### 7.10 `signal.tool.completed`

Meaning:

- tool execution finished

Data:

- `agent_id`
- `tool_call_id`
- `tool_name`
- `return_code`
- optional `stream_id`

### 7.11 `signal.tool.failed`

Meaning:

- tool execution failed

Data:

- `agent_id`
- `tool_call_id`
- `tool_name`
- `error`
- optional `stream_id`

### 7.12 `signal.subagent.started` / `signal.subagent.completed` / `signal.subagent.failed`

Meaning:

- the main agent delegated work to a nested agent with an isolated transcript

The delegated agent uses the parent's `session_id` and has its own `agent_id`.
Normal run, inference, tool, and stream payloads carry `agent_id`; bracket events
have `source: "subagent"`.

Data (started):

- `subagent_type`
- `subagent_agent_id`
- optional `task_name`
- `parent_run_id`
- `parent_tool_call_id`
- optional `task`

Data (completed):

- `subagent_type`, `subagent_agent_id`, `parent_run_id`, `parent_tool_call_id`
- `tool_calls`
- `reference_count`
- `confidence`

Data (failed):

- `subagent_type`, `subagent_agent_id`, `parent_run_id`, `parent_tool_call_id`
- `error`

Frontend guidance:

- group and indent events whose payload `agent_id` matches the bracket's `subagent_agent_id`, under the delegating `parent_tool_call_id`
- treat subagent activity as nested tool/progress display, never as assistant chat text
- the subagent's critical steps and result reach the user only through the major agent's final `info.run.response`; intermediate subagent tool output is informational

## 8. Stream Events

Tool stdout/stderr are `EventType.STREAM_CHUNK` events on the output plane. Their
typed `StreamChunk` payload contains:

- `agent_id`
- `stream_id`
- `tool_call_id`
- `channel`
- `content`

Envelope correlation supplies `request_id`, `session_id`, and `run_id`. Current
`channel` values are:

- `stdout`
- `stderr`

The in-process output queue preserves arrival order, so the event has no sequence
field. A wire bridge may add a transport-local sequence number when its delivery
semantics require reordering.

Frontend guidance:

- correlate stream chunks by envelope `request_id` and payload `tool_call_id`
- render stream output separately from assistant chat bubbles
- do not treat stream chunks as assistant text

Recommended rendering:

- debug / inspector views may show full stdout and stderr
- normal chat mode may summarize completed tool execution instead of printing every chunk

## 9. Request Lifecycle

For each frontend action or internal runtime request:

1. create a new `request_id`
2. submit one typed `request.*` event to the appropriate inbound plane
3. wait for `signal.accepted` or `signal.error`
4. if accepted, keep listening for correlated `signal.*`, `info.*`, and stream
   events
5. complete the operation when its terminal event or internal completion arrives

`request.tool.exec` is the internal exception: its `exec_id` resolves the
runtime's pending waiter, while observable tool lifecycle and stream events remain
correlated by the parent `request_id`.

For a frontend `request.run.message`, the terminal condition today is:

- receipt of `info.run.response` (with `mode` `final` or `interrupted`)
- or receipt of `signal.error`
- or receipt of `signal.busy` (the run never started; nothing else will follow
  for this `request_id`)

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
- `agent_category`
- `instruction_names`
- `user_system_prompt`
- `enable_session_memory`
- `enable_user_profile_memory`
- `enable_long_term_memory`
- `max_iterations`
- `api_key`

Notes:

- `api_key` is special
- it is used to seed the in-memory secret store
- it is not meant to be persisted in storage
- later requests may reuse a configured `secret_name`
- `agent_category` is backend-owned for normal triage flows, but may be set to `custom` when explicit instruction names are provided directly
- `instruction_names` selects backend-owned markdown instructions by name
- `user_system_prompt` is optional user-provided prompt text layered after the backend instruction chain
- `enable_session_memory` defaults to on and controls simple session-memory retrieval/write behavior
- `enable_user_profile_memory` is scaffolded for now and defaults to off
- `enable_long_term_memory` is scaffolded for now and defaults to off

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

## 13. Compatibility Notes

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
- route by `request_id`, `session_id`, and `run_id`
- keep transport parsing separate from rendering logic

## 14. Current Gaps

These parts are planned but not complete yet:

- interactive `request.tool.confirm`
- real `waiting_instruction` pause/resume behavior
- richer recovery and resume payloads
- broader multi-client coordination rules

Now available (previously listed as gaps):

- mid-run `request.run.stop`: the backend loop is concurrent, so a run can be
  interrupted while it is still executing (see §2.1)
- `signal.busy` for a second concurrent run on the same session (see §7.2.1)

Frontends can still wire the prototype now by treating tool confirmation as
unsupported and using the implemented request flows only.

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
- handle `signal.busy` as a soft "session still working" reply, not a failure
- keep the composer live during a run; `request.run.stop` can interrupt it and
  independent requests (status, secrets) are answered in parallel
- ignore `request.tool.confirm` for now unless backend support is added
