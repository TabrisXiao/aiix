# aiix Interface-Protocol Layer

## 1. Purpose

`aiix_interface` is the **shared frontend core** that sits between an aiix frontend
and the backend's always-on `ApplicationCore` (see [spec.md](spec.md) §6.2.1).

Every frontend needs the same things: launch the backend, speak framed stdio, stay
responsive while a run streams, correlate requests, track session/run state, and
load customizable settings. That logic used to be copy-pasted into the CLI and the
TUI. It now lives here **once**, and a frontend adds only presentation on top.

- The **CLI** is the native interface: a *plain-text* renderer over this layer.
- The **TUI** is a *rendered* frontend over the same layer (future; still on its
  own client for now — see [tui.md](tui.md)).

```mermaid
flowchart LR
    subgraph FRONTENDS["Frontends (presentation only)"]
        CLI["CLI — plain text<br/>CliRenderer"]
        TUI["TUI — rendered<br/>(future)"]
    end
    subgraph LAYER["aiix_interface (shared core)"]
        IP["InterfaceProtocol<br/>lifecycle · actions · correlation · state"]
        CFG["InterfaceConfig<br/>customization"]
    end
    BE["aiix backend<br/>ApplicationCore (framed stdio)"]

    CLI -->|observer + actions| IP
    TUI -->|observer + actions| IP
    IP <-->|framed stdio| BE
    CFG --> IP
```

## 2. The Split

| Concern | Owner |
| --- | --- |
| Launch / terminate the backend process | layer (`InterfaceProtocol`) |
| Framed stdio wire format | layer (reuses `aiix.boundary.stdio_transport`) |
| Reader thread (stay responsive during a run) | layer |
| Request correlation, busy/active-run/inflight state | layer |
| Customizable settings (backend command, session defaults, key) | layer (`InterfaceConfig`) |
| Turning traffic into output (text, widgets, colors) | frontend (observer) |
| Input loop, slash commands, key bindings | frontend |

The layer is a **pure protocol client**: the only backend imports allowed are the
shared wire-format helpers (`stdio_transport`, `domain.protocol` id/timestamp
helpers). It never imports `aiix.runtime` / `aiix.application` / `aiix.storage`.

## 3. `InterfaceProtocol` API

Construct with an `InterfaceConfig` and an observer, then drive it:

**Lifecycle**

- `start()` — launch the backend subprocess and the reader thread
- `stop()` — stop the session, terminate the backend, join the reader
- `is_running()` — whether the backend process is alive

**Actions**

- `check_status()` — backend readiness handshake (blocking)
- `create_session() -> str` — create a session, return its id (blocking)
- `send_message(content) -> str` — send a chat turn; **non-blocking**, returns the
  request id. The observer presents streamed activity and the final reply.
- `interrupt_run()` — interrupt the active run (fire-and-forget → `request.run.stop`)
- `stop_session()` — stop the current session (blocking)
- `set_secret(value, secret_name=None) -> dict` — store/clear the API key (blocking)
- `refresh_secret_status(secret_name=None) -> dict` — report key status (blocking)

**Run state**

- `has_active_work() -> bool` — a chat request is still awaiting a terminal reply
- `drain(timeout=None) -> bool` — wait for in-flight turns to finish (so a piped
  "message then exit" still captures the whole turn)
- `session_id`, `active_run_request_id` — read-only properties

Blocking calls (handshakes) register a correlation record that the reader thread
fills; they never own the read loop. Chat is non-blocking so the frontend's input
path stays free to send another message or an interrupt mid-run — this is what
makes the frontend match the always-on backend.

## 4. `InterfaceObserver`

The frontend implements four callbacks. They may run on the reader thread
(incoming) or the caller thread (outgoing), so implementations should be quick and
must not call back into blocking layer methods.

- `on_request_sent(request)` — one outgoing request (for a protocol inspector/log)
- `on_control_message(message)` — one incoming control-plane message
- `on_stream_chunk(headers, content)` — one stdout/stderr stream chunk
- `on_backend_closed()` — the backend stream closed unexpectedly (not fired on an
  intentional `stop()`)

The layer does all correlation and run-state bookkeeping **before** notifying the
observer, so the observer is pure presentation. `NullObserver` is provided for
headless/test use.

Message types a frontend typically renders (contract in
[ui-backend-contract.md](ui-backend-contract.md)): `event.run.response`
(`final` / `interrupted`), `signal.busy`, `signal.error`, `event.run.status`,
`event.agent.inference`, `event.tool.*`, `event.subagent.*`.

## 5. `InterfaceConfig` (customization)

Resolves settings with a clear precedence (later wins):

1. built-in defaults
2. `~/.aiix_cli/config.json` (shared customization folder; see [tui.md](tui.md) §6)
3. environment (e.g. `OPENAI_API_KEY`)
4. explicit overrides from the frontend (CLI flags, TUI options)

Fields: `backend_command` / `backend_cwd` / `backend_env` (how to launch the
backend), `session_title` + `session_config` (forwarded as `session_config` on
session creation), `api_key` (seeded into the backend secret store, never
persisted), and `request_timeout` / `drain_timeout`.

`config.json` shape (all optional; unknown keys ignored):

```json
{
  "backend": { "python": "python", "args": ["-m", "aiix.main", "--mode", "stdio"] },
  "session": { "provider": "openai", "model": "gpt-4.1-mini" },
  "session_title": "CLI Session"
}
```

## 6. How the CLI uses it

[src/aiix/cli.py](../src/aiix/cli.py) is now presentation-only:

- `CliRenderer` implements `InterfaceObserver`, turning messages into terminal
  text (assistant reply, busy hint, interrupted notice, tool activity, streamed
  output) plus the optional `--log` protocol view and Windows console colors.
- `run_cli` builds `InterfaceConfig.load(...)`, an `InterfaceProtocol`, wires the
  renderer, and runs the input loop. `/stop` and `Ctrl+C` call `interrupt_run()`;
  a busy session shows a soft hint; `/api <key>` calls `set_secret`; `drain()`
  runs before exit.

The CLI holds **no** transport, subprocess, or correlation code anymore.

## 7. How the TUI will use it (future)

The TUI keeps its own presentation (Textual widgets) but replaces its private
`aiix_tui/client.py` with an `InterfaceProtocol` + a widget-driving observer. That
gets it the always-on behavior (busy, mid-run stop) for free and removes the
duplicated transport client. Until then the TUI runs on its own synchronous client
and this migration is tracked in [../task.md](../task.md).

## 8. Boundary Rules

- frontends depend on `aiix_interface`, never on backend internals
- `aiix_interface` depends only on the shared wire-format helpers from the backend
- presentation never leaks into the layer; transport never leaks into a frontend
