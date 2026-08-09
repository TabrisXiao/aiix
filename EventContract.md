# Typed Event Implementation Notes

Status: **implemented**. This document records the rationale and efficiency details
behind the minimal typed structure carried by `EventBus`. The canonical event
catalog, participant rules, lifecycle, and frontend exchange guidance live in
[docs/event-communication-contract.md](docs/event-communication-contract.md).
The typed structure replaced the free-form dictionaries that used to ride the bus
with a small, slotted representation that is cheaper to allocate, faster to
dispatch on, and safe to construct.

It lives in [src/aiix/orchestration/event_contract.py](src/aiix/orchestration/event_contract.py).
Sections below describe the shipped design; §1 keeps the "before" state for context.

---

## 1. Why change the current shape

Today every item on the bus is a `dict` produced from `ProtocolMessage.to_dict()`
(inbound is parsed back with `from_dict`). That envelope carries **ten** fields:

```
schema_version, type, id, timestamp, direction, data, request_id,
session_id, run_id, sequence, source
```

For an **in-process** bus this is wasteful:

- **Four fields are wire ceremony.** `schema_version` is always `"0.1"`, `direction`
  is derivable from `source`, `id` is a per-message UUID no consumer reads, and
  `timestamp` is only useful for a trace log. They cost a string allocation each and
  are validated on every inbound parse for no in-process benefit.
- **`data` is an unbounded dict.** Its keys vary by `type` and are only known by
  reading the builder and the renderer. Every message allocates a dict; every read
  is a string-keyed lookup with no validation and easy typos (the `"Run interrupt
  requested."` trailing-period bug earlier was exactly this class of error).
- **Double round-trip.** The event sink builds a `ProtocolMessage`, calls
  `to_dict()`, and the consumer reads dict keys — two representations for one event.
- **Streams are the hot path.** Every stdout/stderr chunk allocates a fresh headers
  dict; a busy shell command produces thousands.

## 2. Design goals

- **Minimal envelope.** Keep only the fields a consumer actually reads.
- **Typed payloads.** Replace `data` with slotted payload objects, one per event
  type — no dict, attribute access, construct-time shape.
- **Objects on the bus, not dicts.** Emit the `Event` itself; skip `to_dict()` in
  process. Serialization belongs only at a wire bridge (§7).
- **Cheap and immutable.** `slots=True, frozen=True` everywhere: no per-instance
  `__dict__`, hashable, safe to share across threads.
- **Fast dispatch.** `type` and `source` are enums (singletons), so routing is an
  identity/dict-key check, not string compares.

## 3. The `Event` envelope

```python
from __future__ import annotations
from dataclasses import dataclass
from enum import Enum


class Source(Enum):
    """Which module produced the event (the inbound `source` signature)."""
    FRONTEND = "frontend"
    AGENT_RUNTIME = "agent_runtime"
    ORCHESTRATOR = "orchestrator"   # producer of outbound signals + info (was "backend")
    SUBAGENT = "subagent"           # delegated-subagent bracket events


@dataclass(slots=True, frozen=True)
class Event:
    """One item on the EventBus: a typed contract event with correlation."""

    type: EventType              # §4 — the closed set of contract types
    source: Source
    payload: Payload             # §5 — a slotted payload matched to `type`
    request_id: str | None = None
    session_id: str | None = None
    run_id: str | None = None
```

**Dropped from the wire envelope:** `schema_version`, `id`, `timestamp`,
`direction`, `seq`. They are not part of the in-process contract; a wire bridge
re-adds them at the boundary (§7). `direction` is implied by `source`
(`FRONTEND`/`AGENT_RUNTIME` are inbound, `ORCHESTRATOR`/`SUBAGENT` are outbound), and
`seq` is only needed to reorder stream chunks over a transport — in-process the
single-consumer output queue already preserves their arrival order.

**Kept:** `type`, `source`, and correlation (`request_id`/`session_id`/`run_id`).
These are exactly the fields consumers read (the dispatch loop routes on `type`;
correlation drives the renderer and run tracking).

The bus's old output-wrapper `BusItem(kind, payload)` collapses into `Event`: the
`kind="event"` / `"stream"` / signal distinction is now just the `type`. Frontend
**chrome** items that never crossed the orchestration boundary (`system`,
`response`, `closed`) are presentation-only and stay out of this contract (§6).

## 4. `EventType` — the closed set

A single enum lists every contract type, so a typo is a `NameError`, not a silent
miss, and dispatch is a dict lookup on a singleton.

```python
class EventType(Enum):
    # -- inbound requests (source: FRONTEND) --
    WORKSPACE_INIT    = "request.workspace.init"   # first startup step (§4.2)
    STATUS_CHECK      = "request.backend.status_check"
    SESSION_CREATE    = "request.session.create"
    SESSION_CONFIG_UPDATE = "request.session.update_config"
    SESSION_STOP      = "request.session.stop"
    RUN_MESSAGE       = "request.run.message"
    RUN_STOP          = "request.run.stop"        # emergency plane
    SECRET_SET        = "request.secret.set"
    SECRET_STATUS     = "request.secret.status"
    TOOL_CONFIRM      = "request.tool.confirm"
    # -- inbound (source: AGENT_RUNTIME) --
    TOOL_EXEC         = "request.tool.exec"        # internal inversion

    # -- outbound signals: workflow-activity indicators (§4.1) --
    # handshake / first reply (exactly one per request)
    ACCEPTED          = "signal.accepted"
    BUSY              = "signal.busy"
    ERROR             = "signal.error"
    # status + lifecycle + progress (enum/indicator payloads)
    WORKSPACE_STATUS  = "signal.workspace.status"
    BACKEND_STATUS    = "signal.backend.status"
    SECRET_STATUS_EV  = "signal.secret.status"
    SESSION_STATUS    = "signal.session.status"
    SESSION_UPDATED   = "signal.session.updated"
    RUN_STATUS        = "signal.run.status"
    AGENT_INFERENCE   = "signal.agent.inference"
    TOOL_CALL_REQUESTED = "signal.tool.call_requested"
    TOOL_STARTED      = "signal.tool.started"
    TOOL_COMPLETED    = "signal.tool.completed"
    TOOL_FAILED       = "signal.tool.failed"
    SUBAGENT_STARTED  = "signal.subagent.started"
    SUBAGENT_COMPLETED = "signal.subagent.completed"
    SUBAGENT_FAILED   = "signal.subagent.failed"

    # -- outbound info: content the client consumes as the result (§4.1) --
    RUN_RESPONSE      = "info.run.response"

    # -- stream plane --
    STREAM_CHUNK      = "stream.chunk"
```

The `.value` preserves the exact wire string, so logs and a future wire bridge stay
compatible; in-process code compares members, not strings.

### 4.1 The three message classes

Every contract message is one of four families, split by role rather than by wire
detail:

- **`request.*`** — inbound: a party asks the orchestrator to do something (carries
  the command/data in). From the frontend (`source: frontend`) or the runtime
  (`request.tool.exec`, `source: agent_runtime`).
- **`signal.*`** — outbound: a **workflow-activity indicator**. Signals are the
  orchestrator's internal communication and workflow tracing surfaced to observers:
  handshakes (`accepted`/`busy`/`error`), status/lifecycle enums
  (`run.status`, `session.status`, `backend.status`, …), and progress
  (`agent.inference`, `tool.*`, `subagent.*`). A signal's payload is a small,
  categorical indicator of *what the workflow is doing*, not the substantive result.
- **`info.*`** — outbound: a **content carrier**. Info messages deliver the actual
  message/content the client consumes as the result — today just
  `info.run.response` (the assistant's answer). They are not indicators, so they are
  not signals. This channel is where future content deliverables would live.
- **`stream.chunk`** — outbound on the stream plane: streamed tool stdout/stderr.

The dividing line for outbound is: *is this message an indicator of workflow
activity (a status/enum/handshake), or does it carry the actual content the user
reads?* Indicators are `signal.*`; content is `info.*`. This is why `run.status`
(an enum) is a signal while `run.response` (a message) is info.

### 4.2 Workspace init is the first step of startup

`WORKSPACE_INIT` carries a folder path and is the first state-changing event the
orchestrator receives; a read-only status check is also safe before it. Before
sending init, the frontend prepares the workspace: it
creates the `~/.aiix` folder (when absent) and writes a full `config.json`. The
orchestrator starts *uninitialized* — it has no storage, no services — and every
other request is rejected with `signal.error` (`code: NOT_INITIALIZED`) until the
workspace is established.

On success it creates its runtime subfolders, **loads** `core` from the
frontend-written `config.json` (it never writes the file), binds its services, and
replies `signal.accepted` + `signal.workspace.status` (`status: "ready"` with the
resolved paths). **On failure it reports `signal.error` (`code: INIT_FAILED`) and
stops** — a backend with no usable workspace has nothing to serve.

```text
<workspace>/
  config.json   # integrated config; written by the frontend before init, read by the backend
  temp/         # scratch files and scripts
  sessions/     # one self-contained file per session (config, context, runs)
  profiles/     # cross-session user profile records
  memories/     # cross-session memory records
```

Sessions are self-contained: each session file carries its own `messages` (the
conversation context needed to restore it) and `runs`, so there is no separate
message or run store.

`config.json` is **integrated**, prepared by the frontend up front — *before* the
backend starts — so the configuration is ready when the orchestrator loads it. The
frontend combines the backend's own default `core` section (from
`aiix.orchestration.workspace.default_core_config()`, the tool the backend provides
for this) with its own sections (`cli` / `secrets`, shipped in
`aiix_interface/default_config.json`) and writes the whole file. The orchestrator
only ever reads `core`. Resolution still layers the shipped
`aiix/config/default_config.json` `core` under the workspace file, so a partial
config keeps every default it does not mention. `core.agent` supplies the default
session config, while `core.models` maps each selectable model name to its
`adapter_type` and `credential_name`. A per-session `session_config` on
`SESSION_CREATE` still wins:

> shipped defaults → workspace `config["core"]["agent"]` → per-session `session_config`

`core.stream_activity` (default off) is the activity-trace switch. When on, the
orchestrator **echoes every inbound event onto the output plane** before dispatching
it — so a frontend receives the actual `request.*` alongside the `signal.*`/`info.*`
it triggers. The CLI renders these into a one-line `[trace]` per `request_id`: the
echoed request anchors the line and each later signal (matched by `request_id`)
extends it (`[trace] run.message --> accepted --> run.status(running) --> …`), with
no need to reconstruct the request type from a reply. Whether the CLI *renders* the
trace is its own choice (`--log` / `cli.develop_mode`); `stream_activity` only governs
whether the data is produced.

Emergency routing is a property of the type, not a field:
`RUN_STOP` is the only emergency type today — `event.type is EventType.RUN_STOP`
decides `put_emergency` vs `put_input`, so the plane never has to be stored.

## 5. Payloads

`payload` is a small frozen, slotted dataclass chosen by `type`. Each holds only
that event's fields — no dict, no optional soup shared across unrelated events.

```python
class Payload:
    """Marker base; every concrete payload is @dataclass(slots=True, frozen=True)."""

@dataclass(slots=True, frozen=True)
class RunMessage(Payload):
    content: str             # the hot path — only the user's text; session_id is on the envelope

@dataclass(slots=True, frozen=True)
class ToolExec(Payload):
    exec_id: str
    tool_call_id: str
    tool_name: str
    arguments: dict          # tool arguments stay a dict — genuinely open (tool-defined)
    stream_id: str | None = None

@dataclass(slots=True, frozen=True)
class RunResponse(Payload):
    mode: str                # "final" | "interrupted"
    content: str

@dataclass(slots=True, frozen=True)
class Error(Payload):
    request_type: str
    code: str
    message: str
    recoverable: bool
```

The full `type → payload` map (fields listed; each is one slotted dataclass):

| EventType | Payload fields |
| --- | --- |
| WORKSPACE_INIT | `path` |
| WORKSPACE_STATUS | `status`, `root`, `paths` |
| STATUS_CHECK | *(none)* |
| SESSION_CREATE | `title?`, `session_config?` |
| SESSION_CONFIG_UPDATE | `session_config` *(uses envelope `session_id`)* |
| SESSION_STOP | *(uses envelope `session_id`)* |
| RUN_MESSAGE | `content` *(session resolved from envelope `session_id`)* |
| RUN_STOP | *(uses envelope `session_id`)* |
| SECRET_SET | `value`, `secret_name?` |
| SECRET_STATUS | `secret_name?` |
| TOOL_CONFIRM | `tool_call_id`, `decision`, `message?` |
| TOOL_EXEC | `exec_id`, `tool_call_id`, `tool_name`, `arguments`, `stream_id?` |
| ACCEPTED | `request_type`, `summary` |
| BUSY | `request_type`, `summary`, `active_run_id?` |
| ERROR | `request_type`, `code`, `message`, `recoverable` |
| BACKEND_STATUS | `status`, `message`, `units` |
| SECRET_STATUS_EV | `secret_name`, `is_set`, `masked?` |
| SESSION_STATUS | `status` |
| SESSION_UPDATED | `title`, `title_source`, `agent_category?`, `instruction_names?`, `session_metadata?`, `model?` |
| RUN_STATUS | `status`, `agent_id` |
| RUN_RESPONSE | `mode`, `content` |
| AGENT_INFERENCE | `agent_id`, `phase`, `outcome?` |
| TOOL_CALL_REQUESTED | `agent_id`, `tool_call_id`, `tool_name`, `arguments`, `requires_confirmation`, `agent_message?`, `confirmation_options?` |
| TOOL_STARTED | `agent_id`, `tool_call_id`, `tool_name`, `stream_id?` |
| TOOL_COMPLETED | `agent_id`, `tool_call_id`, `tool_name`, `return_code?`, `stream_id?` |
| TOOL_FAILED | `agent_id`, `tool_call_id`, `tool_name`, `error`, `stream_id?` |
| SUBAGENT_STARTED | `subagent_type`, `subagent_agent_id`, `task_name?`, `parent_run_id`, `parent_tool_call_id`, `task?` |
| SUBAGENT_COMPLETED | + `tool_calls`, `reference_count`, `confidence` |
| SUBAGENT_FAILED | + `error` |
| STREAM_CHUNK | see §5.1 |

Two deliberate exceptions stay `dict` because their shape is genuinely open:
`session_config` (user-supplied overrides on session create/update) and tool
`arguments` (each tool defines its own schema). Everything else is fixed and typed.

### 5.2 Sessions are established up front — the run hot path stays tiny

`RUN_MESSAGE` is by far the most frequent event, so it carries **only** `content`.
It does **not** carry `session_config`: a session — and its resolved config — is
created ahead of time via `SESSION_CREATE` (or `SESSION_CREATE_WITH_METADATA` on
resume), and every turn thereafter just references it through the envelope's
`session_id`.

Rules:

- `RUN_MESSAGE` **requires** an existing `session_id` on the envelope. The
  orchestrator resolves that session (with its stored config) and dispatches the
  turn to the agent runtime — a pure lookup-and-dispatch, no config merge, no
  implicit session creation on the hot path.
- Session configuration starts at `SESSION_CREATE`. A mid-conversation change uses
  the explicit `request.session.update_config` request, not a field smuggled onto
  every message. The `/model` frontend command uses this path.

This keeps the common path minimal (one short string + a session id) and makes the
orchestrator's `RUN_MESSAGE` handler a small, allocation-free route to the runtime.

### 5.1 The stream chunk (hot path)

Stdout/stderr chunks are the highest-volume item, so they get the leanest payload —
no per-chunk headers dict:

```python
@dataclass(slots=True, frozen=True)
class StreamChunk(Payload):
    stream_id: str
    tool_call_id: str
    channel: str             # "stdout" | "stderr"
    content: str
```

Its `Event` carries `request_id` / `session_id` / `run_id` for correlation — as
typed fields instead of a rebuilt dict per chunk. In-process, the single-consumer
output queue keeps the chunks in arrival order, so no per-chunk `seq` is stored; a
wire bridge re-adds one only when a transport could reorder them (§7).

## 6. What is *not* on the bus

The frontend renders a few presentation items today via `emit_response` /
`emit_system` / `emit_closed` (`BusItem` kinds `response` / `system` / `closed`).
These never crossed the orchestration boundary — they are the CLI talking to its own
printer. They are **out of this contract**. Keep them as a separate, frontend-local
render channel (a tiny `RenderNotice` type, or a second lightweight queue), so the
`Event` contract stays purely the orchestrator↔party protocol.

## 7. Serialization / the wire bridge

In-process, `Event` objects ride the bus directly — no JSON, no `to_dict()`. The
wire fields live **only** in the transport bridge a future separate UI would add:

- **outbound:** the bridge maps `Event` → wire JSON, stamping `schema_version`,
  a fresh `id`, a `timestamp`, and `direction` from `source`, plus a per-stream
  `seq` on stream chunks so the far side can reorder what the transport may deliver
  out of order.
- **inbound:** the bridge parses wire JSON → `Event`, validating `type` against
  `EventType` and building the matching payload.

So the cost of wire compatibility is paid once, at the boundary, by the one adapter
that needs it — not by every in-process message.

## 8. Efficiency summary

| Change | Win |
| --- | --- |
| Drop 4 wire-only fields | 4 fewer string allocs + validations per message |
| `Event`/payloads `slots=True` | no per-instance `__dict__`; lower memory, faster attr access |
| Objects on the bus (no `to_dict`) | one representation, no dict alloc + key hashing per emit/read |
| `EventType`/`Source` enums | identity/dict dispatch, typo-proof, self-documenting |
| `StreamChunk` slotted payload | no per-chunk headers dict on the hot path |
| `frozen=True` | shareable across threads without copies; hashable for dedup/trace |

## 9. What shipped

1. **`event_contract.py`** in `aiix/orchestration/` — `Source`, `EventType`, the
   `Payload` hierarchy, `Event`, and `StreamChunk`. ✔
2. **`EventBus` carries `Event`** on all three planes; the old `BusItem` wrapper is
   gone. Frontend chrome moved to `RenderNotice` (§6), which shares the output queue
   so the single consumer keeps ordering, but is not part of the contract. ✔
3. **`GatewayEventSink` emits `Event`s** and the **orchestrator dispatches on
   `event.type`** (an enum-keyed table). The `domain/protocol.py` builder functions
   and `ProtocolMessage` were deleted — ~600 lines of dead wire-envelope code; that
   module now holds only the shared id/timestamp helpers. ✔
4. **`GatewayClient` builds `Event`s** (`source=FRONTEND`) and correlates blocking
   startup replies by `event.type`/`request_id`. ✔
5. **`RUN_MESSAGE` tightened** (§5.2): no `session_config` merge, no implicit session
   creation; a missing/unknown `session_id` is rejected with `signal.error`. ✔
6. **Renderer** — `CliRenderer` dispatches on `Event` vs `RenderNotice` and drives
   every formatter directly off `event.type` and the typed `event.payload.*`
   fields. The `to_dict()` bridge is gone from the render path; `Event.to_dict()`
   remains only for `--raw`/`--log raw` serialization and a future wire bridge. The
   one secret-masking case (`session_config.api_key`, which rides only
   `SESSION_CREATE`) is sourced from the typed `SessionCreate` payload. ✔

The observable contract (the `.value` strings) is unchanged, so a future wire client
sees the same protocol. The full smoke suite is green.
