# aiix UI / Backend Communication Contract

## 1. Purpose

This document gives the UI team a practical contract for wiring the `aiix` backend to a UI client.

It is intentionally narrower than [spec.md](C:/Users/Tabris/project/aiix/docs/spec.md). The goal here is to describe:

- what transport the UI should use
- what request and event messages exist
- how one request lifecycle works
- how tool execution streaming works
- what is implemented now versus what is planned later

This document describes the current prototype contract in this repository as of schema version `0.1`.

> **Orchestration refactor (current).** The backend is now the **orchestration
> layer** (formerly the "application core"), and it runs **in-process** with the
> frontend, sharing one bidirectional `EventBus` gateway conduit. There is no
> subprocess and no framed stdio on the run path anymore (see §3). The message
> *shapes* below are unchanged; what changed is the transport (§3), an inbound
> `source` signature (§4), an emergency control plane for interrupts (§7.2.2), and
> an internal `request.tool.exec` contract between the runtime and the orchestrator
> (§6.9). A separate external UI would need a new transport bridge built on top of
> the same `EventBus` contract.

## 2. Boundary Summary

The backend is responsible for:

- session creation and lifecycle
- run lifecycle
- model calls
- tool execution
- tool stdout/stderr streaming
- persistence of backend-owned state

The UI is responsible for:

- collecting user input
- sending protocol requests
- rendering backend signals, events, and stream output
- keeping request correlation in the UI
- later, sending tool confirmation responses when confirmation is implemented

The UI should treat the backend as an event-driven engine. A user action becomes a `request.*` message, and the backend answers with `signal.*` messages (workflow-activity indicators — handshakes, status, progress), `info.*` messages (content results, e.g. the assistant's `info.run.response`), and stream chunks.

### 2.1 Concurrent Request Handling

The backend keeps listening at all times. It does **not** stop reading input while
a run is in progress. This has three consequences the UI can rely on:

- **Busy sessions.** A session runs at most one turn at a time. If the UI sends a
  second `request.run.message` for a session whose run is still active, the
  backend replies with `signal.busy` (see §7.2.1) instead of `signal.accepted`.
  The first run keeps going, untouched.
- **Interrupts land mid-run.** `request.run.stop` is sent on the **emergency
  plane** (§7.2.2) and is serviced ahead of any queued input while the run is still
  executing. The active run unwinds cooperatively — and any live shell subprocess
  is killed — ending with `signal.run.status` = `interrupted`.
- **Independent requests run in parallel.** Requests that do not target the busy
  session's run — `request.backend.status_check`, `request.secret.*`,
  `request.session.create`, and stopping a *different* session — are answered
  immediately even while a run is active.

The UI should therefore keep its composer live during a run: sending more input is
safe, and the backend will answer each request on its own merits.

## 3. Transport

### 3.1 Current Transport — the `EventBus` gateway conduit

The current prototype runs the orchestration layer **in-process** with the
frontend. They share one `EventBus`, a queue-based conduit that carries the
gateway contract in both directions. There is **no subprocess and no framed
stdio** on the run path.

`EventBus` has three planes:

- **input plane** — normal inbound gateway requests. The frontend puts user turns
  here (`put_input`); the runtime also puts its internal `request.tool.exec` here
  (§6.9).
- **emergency plane** — highest-priority inbound control (`put_emergency`),
  drained ahead of the input plane on every dispatch tick. Used for
  `request.run.stop` (§7.2.2).
- **output plane** — outbound control messages and stream chunks, drained by the
  frontend's single renderer (`poll_output`).

A frontend's job is exactly: **parse** user input into a contract request and put
it on the right inbound plane, and **render** the messages it drains from the
output plane. Correlation, run state, session/run lifecycle, and concurrency all
live in the orchestration layer.

The message payloads are the same JSON envelopes described below; they are passed
as in-memory dicts rather than serialized frames. Stream chunks travel as
`{"headers": {...}, "content": "..."}` on the output plane, with the same headers
the framed transport used:

```text
X-Stream-Id: stream_tool_1
X-Tool-Call-Id: tool_1
X-Channel: stdout
X-Sequence: 8
X-Request-Id: req_3
X-Session-Id: sess_1
X-Run-Id: run_1
```

### 3.2 A future external transport

A separate-process UI (e.g. `cliui`) is not wired today. Adding one means bridging
the same `EventBus` contract over a wire — for example a framed stdio or
WebSocket adapter that reads inbound envelopes onto the input/emergency planes and
writes the output plane back out. The message contract in this document is exactly
what such a bridge would carry, so it does not change.

## 4. Message Envelope

All control-plane JSON messages use the same envelope.

Required fields:

- `schema_version`
- `type`
- `id`
- `timestamp`
- `direction`
- `data`

Optional correlation fields:

- `request_id`
- `session_id`
- `run_id`
- `sequence`
- `source`

### 4.1 The `source` signature

Every message carries a `source` naming the module that produced it. On **inbound**
messages the gateway contract expects it set by the producer:

- `frontend` — a user-driven request from the frontend (chat turns, commands,
  secrets, session lifecycle, `request.run.stop`)
- `agent_runtime` — an internal `request.tool.exec` the runtime raised so the
  orchestrator executes a tool on its behalf (§6.9)

On **outbound** messages the orchestration layer sets `source` too — `backend` for
orchestrator/service replies and run events, `subagent` for the delegated-subagent
bracket events (§7.12). A frontend routes by `request_id` first and may use
`source` for grouping or display.

Example:

```json
{
  "schema_version": "0.1",
  "type": "request.run.message",
  "id": "cli_123",
  "timestamp": "2026-04-20T10:00:00Z",
  "direction": "ui_to_backend",
  "request_id": "req_123",
  "session_id": "sess_123",
  "data": {
    "content": "what's my python version?"
  }
}
```

## 5. Correlation Rules

The UI should always track messages by `request_id`.

Rules:

- one UI action should create one new `request_id`
- all backend messages related to that request will reuse that `request_id`
- session-scoped UI state should also track `session_id`
- run-scoped UI state should also track `run_id`
- do not assume messages arrive in only one simple pair; one request may produce many backend events

For rendering, the safest key order is:

1. `request_id`
2. `run_id`
3. `session_id`

## 6. Implemented Requests

These request types are implemented in the current prototype.

### 6.0 `request.workspace.init`

Purpose:

- establish the orchestrator's workspace folder. **This must be the first request**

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
  from `<path>/config.json` (which the user or the UI owns — the orchestrator only
  reads it), layered over the shipped defaults
- **on failure the orchestrator emits `signal.error` (`code: INIT_FAILED`) and
  stops**, so a UI should treat that as a fatal startup error

Expected backend flow:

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

Expected backend flow:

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
    "session_config": {
      "provider": "openai",
      "model": "gpt-4.1-mini"
    }
  }
}
```

Notes:

- `title` is optional
- `session_config` is optional
- if no config is provided, backend default config is used
- if `session_config.api_key` is provided, it is kept in memory and not persisted
- the backend also stores a generated `system` message with non-sensitive runtime environment context for the model
- this generated context is backend-owned and should not be rendered as a normal chat message
- the initial title sent here may be provisional
- the backend may rename the session later after first-turn triage by sending `signal.session.updated`

Expected backend flow:

- `signal.accepted`
- `signal.session.status` with `created`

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
- if `session_id` is omitted, backend may create a new session automatically
- optional `session_config` may be provided to override safe session settings
- on the first message of a new or unclassified session, the backend may rename the session before the normal assistant response is produced
- the rename is delivered through `signal.session.updated`

Expected backend flow:

- `signal.accepted`
- zero or more `signal.run.status`
- zero or more `signal.agent.inference`
- zero or more tool events and stream frames
- `info.run.response`

### 6.4 `request.session.stop`

Purpose:

- stop or mark a session as stopped

Input:

```json
{
  "session_id": "sess_123",
  "data": {
    "session_id": "sess_123"
  }
}
```

Expected backend flow:

- `signal.accepted`
- `signal.session.status` with `stopped`

### 6.5 `request.run.stop`

Purpose:

- interrupt the active run for one session

Input:

```json
{
  "session_id": "sess_123",
  "data": {
    "session_id": "sess_123"
  }
}
```

Expected backend flow:

- `signal.accepted`
- `signal.run.status` with `interrupted`

### 6.6 `request.tool.confirm`

Status:

- designed, but not implemented yet in the current backend

Current backend behavior:

- returns `signal.error` with code `NOT_IMPLEMENTED`

The UI should not depend on this flow yet.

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

Expected backend flow:

- `signal.accepted`
- `signal.secret.status`

### 6.8 `request.secret.status`

Purpose:

- report whether a key is available, adopting one from the backend environment if
  the store is empty (e.g. an exported `OPENAI_API_KEY`)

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

Expected backend flow:

- `signal.accepted`
- `signal.secret.status`

### 6.9 `request.tool.exec` (internal: runtime → orchestrator)

Status:

- internal orchestration↔runtime contract, **not** part of the external UI surface

The runtime does not execute side-effecting tools itself. When the model calls a
tool, the runtime raises a `request.tool.exec` onto the IO **input plane** with
`source: "agent_runtime"` and blocks for the result; the orchestrator runs the tool
on an executor thread, streams its stdout/stderr on the output plane, and returns
the result to the waiting run. This inversion is what lets the orchestrator hold the
kill handle for a running shell command (§7.2.2).

A UI never sends or receives this message. It is documented here so the full set of
messages crossing the `EventBus` conduit is accounted for.

Data:

- `exec_id` — correlates the exec request with its result
- `tool_call_id`, `tool_name`, `arguments`
- `stream_id` — the stdout/stderr stream this exec will produce

## 7. Control Messages From Backend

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

UI behavior:

- show the error to the user
- do not assume the backend process is dead
- if `recoverable` is true, the UI may allow retry or continue interaction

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

UI behavior:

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

The raw secret value is never included. The UI should render only the masked form.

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

Current values used by prototype:

- `running`
- `waiting`
- `completed`
- `interrupted`

Planned later:

- `waiting_instruction`

UI guidance:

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

UI guidance:

- update the visible session title when this event arrives
- treat this as the backend authority for the session name
- replace any provisional title already shown for that `session_id`
- do not create a new session entry when this event arrives; it is an update to the existing session
- optionally show the selected agent category in UI chrome or session details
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

The UI should treat `final` as the user-facing assistant message for the turn. It
should treat `interrupted` as the terminal event for a stopped `request.run.message`
so the turn does not appear to hang; the preceding `signal.run.status` = `interrupted`
carries the same news.

### 7.7 `signal.agent.inference`

Meaning:

- indicates one agent reasoning pass around the model call

Data:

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

- `tool_call_id`
- `tool_name`
- `arguments`
- `requires_confirmation`
- optional `agent_message`
- optional `confirmation_options`

UI guidance:

- show tool name and arguments in an inspectable way
- if `requires_confirmation` is `false`, UI does not need to reply
- if `requires_confirmation` becomes `true` in a future version, UI should pause user-facing progress and gather a decision

### 7.9 `signal.tool.started`

Meaning:

- backend started executing the tool

Data:

- `tool_call_id`
- `tool_name`
- optional `stream_id`

### 7.10 `signal.tool.completed`

Meaning:

- tool execution finished

Data:

- `tool_call_id`
- `tool_name`
- `return_code`
- optional `stream_id`

### 7.11 `signal.tool.failed`

Meaning:

- tool execution failed

Data:

- `tool_call_id`
- `tool_name`
- `error`
- optional `stream_id`

### 7.12 `signal.subagent.started` / `signal.subagent.completed` / `signal.subagent.failed`

Meaning:

- the major agent delegated an investigation to a subagent that runs in an isolated context

The subagent runs on its own isolated `session_id`. Its activity is emitted through the normal `signal.run.status`, `signal.agent.inference`, and `signal.tool.*` events (plus stream frames) carrying that `subagent_session_id`. The bracket events themselves have `source: "subagent"`.

Data (started):

- `subagent_type`
- `subagent_session_id`
- `parent_run_id`
- `parent_tool_call_id`
- optional `task`

Data (completed):

- `subagent_type`, `subagent_session_id`, `parent_run_id`, `parent_tool_call_id`
- `tool_calls`
- `reference_count`
- `confidence`

Data (failed):

- `subagent_type`, `subagent_session_id`, `parent_run_id`, `parent_tool_call_id`
- `error`

UI guidance:

- group and indent inner events whose `session_id` matches the `subagent_session_id` from `started`, under the delegating `parent_tool_call_id`
- treat subagent activity as nested tool/progress display, never as assistant chat text
- the subagent summary reaches the user only inside the major agent's final `info.run.response`; the intermediate subagent search/read output is informational

## 8. Stream Frames

Tool stdout/stderr do not come back as JSON events. They arrive as `text/plain` frames.

Current stream headers:

- `X-Stream-Id`
- `X-Tool-Call-Id`
- `X-Channel`
- `X-Sequence`
- `X-Request-Id`
- `X-Session-Id`
- `X-Run-Id`

Current `X-Channel` values:

- `stdout`
- `stderr`

UI guidance:

- correlate stream chunks by `X-Request-Id` and `X-Tool-Call-Id`
- render stream output separately from assistant chat bubbles
- do not treat stream chunks as assistant text
- preserve chunk order using `X-Sequence` when needed

Recommended rendering:

- debug / inspector views may show full stdout and stderr
- normal chat mode may summarize completed tool execution instead of printing every chunk

## 9. Recommended UI Request Lifecycle

For each user action:

1. create a new `request_id`
2. send one `request.*` control message
3. wait for `signal.accepted` or `signal.error`
4. if accepted, keep listening for follow-up `signal.*` / `info.*` messages and stream frames
5. complete the UI turn when the terminal event for that request arrives

For `request.run.message`, the terminal UI condition today is:

- receipt of `info.run.response` (with `mode` `final` or `interrupted`)
- or receipt of `signal.error`
- or receipt of `signal.busy` (the run never started; nothing else will follow
  for this `request_id`)

## 10. Typical Chat Flow

Example for one tool-using run:

1. UI sends `request.run.message`
2. backend sends `signal.accepted`
3. if this is the first message for a new or unclassified session, backend may send `signal.session.updated`
4. UI replaces the provisional session title with the new title from that event
5. backend sends `signal.run.status` with `running`
6. backend sends `signal.agent.inference` with `start`
7. backend sends `signal.agent.inference` with `done`
8. backend sends `signal.tool.call_requested`
9. backend sends `signal.tool.started`
10. backend sends zero or more `text/plain` stream frames
11. backend sends `signal.tool.completed`
12. backend sends `signal.agent.inference` with `start`
13. backend sends `signal.agent.inference` with `done`
14. backend sends `signal.run.status` with `completed`
15. backend sends `info.run.response`

## 11. Session Config Contract

The UI may pass `session_config` in:

- `request.session.create`
- `request.run.message`

Current safe fields the backend understands:

- `provider`
- `model`
- `secret_name`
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

If `session_config` is omitted, backend uses its default JSON config.

## 12. UI Rendering Guidance

The UI should separate these display classes:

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

This contract is still prototype-level. The UI should assume the following may evolve:

- additional event types
- richer run statuses
- approval-required tool flow
- partial assistant streaming
- transports beyond `stdio`

The safest integration approach is:

- strictly validate required envelope fields
- tolerate unknown `type` values
- tolerate unknown fields inside `data`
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

The UI can still wire the prototype now by treating tool confirmation as unsupported and using the implemented request flows only.

## 15. Minimal Wiring Checklist For UI Team

- drive the shared `EventBus` conduit: put requests on the input plane, put
  `request.run.stop` on the emergency plane, drain the output plane (§3). A
  separate-process UI first bridges this conduit over a wire.
- set `source: "frontend"` on every request you send (§4.1)
- send JSON control messages with the shared envelope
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
