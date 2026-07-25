# aiix Interface-Protocol Layer

## 1. Purpose

> **Orchestration refactor (current).** This document predates the orchestration
> refactor and describes the earlier two-process design. What changed: the backend
> is now the in-process **orchestration layer** (`aiix.orchestration.Orchestrator`);
> `InterfaceProtocol` is **dissolved** — its correlation/run-state/dispatch moved
> into the orchestrator, and its frontend-facing surface is now
> `aiix_interface.GatewayClient` (build contract requests, blocking startup,
> send/interrupt, secrets). `EventBus` moved to `aiix.orchestration.event_bus` and is
> the shared **gateway conduit** with three planes (input, emergency, output);
> input now carries **contract dicts**, not raw lines. Sections about launching a
> subprocess and framed stdio no longer apply (single process). Input
> classification, the `/command` registry, `!terminal`, config, and the OS secret
> vault remain frontend-side, as described below. See [../draft.md](../draft.md).

`aiix_interface` is the **shared frontend core** that sits between an aiix frontend
and the orchestration layer's always-on `Orchestrator` (formerly `ApplicationCore`;
see [spec.md](spec.md) §6.2.1).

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
| Buffering all output and input on queues (`EventBus`) | layer |
| Turning queued output into text/widgets/colors; feeding terminal input | frontend |

All I/O crosses the boundary through one `EventBus` (§5): the protocol pushes
every structured output onto its output queue and reads input from its input queue.
A frontend never receives push-callbacks — it drains the output queue and feeds the
input queue on its own terms.

The layer is a **pure protocol client**: the only backend imports allowed are the
shared wire-format helpers (`stdio_transport`, `domain.protocol` id/timestamp
helpers). It never imports `aiix.runtime` / `aiix.application` / `aiix.storage`.

## 3. `InterfaceProtocol` API

Construct with an `InterfaceConfig` and (optionally) an `EventBus`, then drive it:

**Lifecycle**

- `start()` — launch the backend subprocess and the reader thread
- `stop()` — stop the session, terminate the backend, join the reader
- `is_running()` — whether the backend process is alive

**Actions**

- `check_status()` — backend readiness handshake (blocking)
- `create_session() -> str` — create a session, return its id (blocking)
- `send_message(content) -> str` — send a chat turn; **non-blocking**, returns the
  request id. Streamed activity and the final reply arrive as events on the IO queue.
- `interrupt_run()` — interrupt the active run (fire-and-forget → `request.run.stop`)
- `stop_session()` — stop the current session (blocking)
- `set_secret(value, secret_name=None, persist=True) -> dict` — store/clear the API
  key; also saves it to the OS credential vault by default (see §6). The status
  dict adds `persisted` and `store`.
- `refresh_secret_status(secret_name=None) -> dict` — report key status (blocking)
- `load_stored_api_key() -> str | None` / `has_stored_api_key() -> bool` — read the
  key from the OS credential vault
- `secret_store_label` / `secret_store_is_persistent` — describe the active vault

**Run state**

- `has_active_work() -> bool` — a chat request is still awaiting a terminal reply
- `drain(timeout=None) -> bool` — wait for in-flight turns to finish (so a piped
  "message then exit" still captures the whole turn)
- `session_id`, `active_run_request_id` — read-only properties

**Input / IO**

- `io` — the `EventBus` conduit (§5); a frontend drains `io.poll_output()` and
  feeds `io.put_input()` (or uses the helpers below)
- `handle_input(text) -> InterfaceResponse` — classify one line, act on it (see §4),
  push the result onto the IO output queue, and return it
- `feed_input(text)` — push a line onto the IO input queue
- `process_next_input(timeout=None) -> InterfaceResponse | None` — read the next line
  from the IO input queue and handle it (this is the protocol reading input from IO)
- `register_command(name, handler, summary="")` / `list_commands()` — extend the
  internal-command set (e.g. a TUI adds `/theme`)

Blocking calls (handshakes) register a correlation record that the reader thread
fills; they never own the read loop. Chat is non-blocking so the frontend's input
path stays free to send another message or an interrupt mid-run — this is what
makes the frontend match the always-on backend.

## 4. Input handling & structured responses

`handle_input(text)` is where the layer "parses input and maps it to commands,
function calls, etc." It classifies one line by its leading symbol and returns an
`InterfaceResponse` — a structured, JSON-serializable result a frontend renders.

Classification:

| Input | Meaning |
| --- | --- |
| plain text | a **conversation** message sent to the application core |
| `/command [args]` | an **internal command** (executed, or `UNKNOWN_COMMAND`) |
| `!command` | a **terminal command** run in the local shell |
| `//text` / `!!text` | escape → a literal message starting with `/` or `!` |

A **conversation** result is only an acknowledgement (`kind: "conversation"`,
`data.request_id`); the assistant reply still streams asynchronously through the
observer. An **internal command** runs its handler; an unknown one returns an
error result. A **terminal command** runs via the shell with stdin detached, and
its captured stdout/stderr/exit code come back in the result.

### `InterfaceResponse` (the JSON contract)

Every result serializes (`.to_dict()` / `.to_json()`) to the same section layout:

```json
{
  "schema_version": "0.1",
  "kind": "conversation | internal_command | terminal_command | error",
  "input": "the raw input line",
  "status":  { "ok": true, "code": "OK", "detail": "optional" },
  "message": { "role": "system|assistant|error|output|user", "text": "to display" },
  "data":    { "…": "kind-specific (request_id, command, stdout, stderr, …)" },
  "directive": "quit | clear | null"
}
```

- `status` — machine-readable outcome (`code` values: `OK`, `DISPATCHED`,
  `UNKNOWN_COMMAND`, `COMMAND_FAILED`, `TERMINAL_ERROR`, `TERMINAL_TIMEOUT`, …)
- `message` — the human-facing content; a dumb renderer can just print `text`
- `data` — structured extras (e.g. a terminal command's `return_code`)
- `directive` — an optional frontend lifecycle action (`quit`, `clear`) the layer
  cannot perform itself; the frontend honors it

### Internal commands

A `CommandRegistry` maps names to handlers. Built-ins: `/help`, `/stop`,
`/status`, `/api`, `/model`, `/reinit`, `/exit` (+ `/quit`, `/q`), `/clear`.
`/model` lists `core.models` and accepts either `/model <number-or-name>` or a
number on the next input line. `/exit` and
`/clear` carry a `directive`; the rest map to layer actions (`/reinit` recreates
the `.aiix` workspace — see §6). Frontends add their own with `register_command`,
so the command set is the single seam where UI- or plugin-defined commands plug in.

## 5. `EventBus`

`EventBus` is the queue-based conduit for all I/O between the protocol and a
frontend. The protocol never prints or reads the terminal itself; it goes through
this object.

**Output queue** — the protocol pushes an `BusItem(kind, payload)` for everything
it produces; a frontend drains it (`poll_output(block, timeout)` /
`drain_output()`). Kinds:

- `request` — an outgoing protocol request envelope (for a trace/inspector)
- `event` — an incoming backend control message (`signal.run.*`, `signal.*`,
  `signal.tool.*`, `signal.subagent.*`, …)
- `stream` — a tool stdout/stderr chunk: `{"headers": {...}, "content": "..."}`
- `response` — an `InterfaceResponse.to_dict()` from `handle_input`
- `system` — frontend chrome text a frontend chose to route through the queue
- `closed` — the backend stream closed unexpectedly (not on an intentional `stop()`)

**Input queue** — a frontend pushes lines (`put_input(text)` / `close_input()`); the
protocol reads them (`read_input()`, via `process_next_input()`).

Why a queue and not push-callbacks: with a single output queue drained by one
consumer, output no longer races between the reader thread and the input path — the
issue that motivated this object. The protocol enqueues each event **before**
releasing a blocking waiter, so a handshake's trace is queued ahead of any chrome a
synchronous caller emits next, and the single consumer renders them in order.

Message types a frontend typically renders (contract in
[ui-backend-contract.md](ui-backend-contract.md)): `info.run.response`
(`final` / `interrupted`), `signal.busy`, `signal.error`, `signal.run.status`,
`signal.agent.inference`, `signal.tool.*`, `signal.subagent.*`.

## 6. `InterfaceConfig` and the `.aiix` workspace

### The workspace

The layer keeps everything for a user in one **`.aiix` workspace** folder. On
`InterfaceProtocol.start()` it is created if missing, with this structure:

```text
.aiix/
  config.json     # interface + session settings (this section)
  sessions/       # backend session data — the restorable state (see below)
  temp/           # scratch / temp files
```

The workspace is `~/.aiix` by default, or `$AIIX_HOME` when set (tests point that
at a temp dir so they never touch the real home). The layer then **tells the
backend to use it** by setting these in the backend subprocess environment:

- `AIIX_WORKSPACE` = the workspace root
- `AIIX_DATA_ROOT` = `<workspace>/sessions` — where the backend persists sessions,
  runs, and messages (so a session can be restored later)
- `AIIX_TEMP_DIR` = `<workspace>/temp`

`config.json` is a **verbatim copy of the bundled initial config**
([src/aiix_interface/default_config.json](../src/aiix_interface/default_config.json)),
written only when absent so a user's edits are never overwritten. That same
bundled file is also the source of first-run defaults before the copy is written.

The `/reinit` command (`InterfaceProtocol.reinitialize_workspace()`) recreates the
workspace as if fresh: it re-creates any missing folders and **resets config.json
to the bundled initial** (`force`). Existing session data under `sessions/` is left
untouched.

### Settings resolution

`InterfaceConfig` resolves settings with a clear precedence (later wins):

1. built-in defaults
2. `<workspace>/config.json`
3. environment (e.g. `OPENAI_API_KEY`)
4. explicit overrides from the frontend (CLI flags, TUI options)

Fields: `workspace` (the `.aiix` folder; derived `config_path` / `sessions_dir` /
`temp_dir`), `develop_mode` (interface behavior — see below), `backend_command` /
`backend_cwd` / `backend_env` (how to launch the backend), `api_key` (seeded into
the backend secret store, never persisted by the backend), `secret_name` /
`credential_service` / `use_credential_store` (persistent secret storage, see §7),
and `request_timeout` / `drain_timeout`.

`config.json` **holds no session information** — session settings
(`session_config` / `session_title`) are set programmatically, not from the file.
Its `cli` section holds interface behavior; today the only option is
`develop_mode`, which turns on the protocol trace log by default (the CLI renders
it as if `--log` were passed; an explicit `--log` still wins).

`config.json` shape (all optional; unknown keys ignored):

```json
{
  "cli": { "develop_mode": false },
  "backend": { "python": "python", "args": ["-m", "aiix.main", "--mode", "stdio"] },
  "secrets": { "service": "aiix", "name": "openai_api_key", "use_credential_store": true }
}
```

## 7. Secrets (persistent, OS-native)

The backend keeps API keys only in process memory and never writes them to disk
(spec §7.8). That is correct, but it would force the user to re-enter the key on
every launch. The interface layer closes that gap on the **client** side with
`aiix_interface.secrets`.

Flow:

1. The user enters a key once (CLI `/api <key>`, or a TUI field). `set_secret`
   forwards it to the backend **and** saves it to the OS credential vault.
2. On the next `create_session()`, if no key was passed explicitly, the layer
   loads the saved key from the vault and seeds it via `session_config.api_key`
   (the backend moves it into its in-memory store, still never persisting it).
3. A new value entered by the user overwrites the stored one; an empty value
   clears it from both the backend and the vault.

Vaults, by platform (`resolve_secret_store()` picks one):

| Platform | Store |
| --- | --- |
| Windows | Windows Credential Manager (`advapi32` `Cred*` APIs via ctypes) |
| macOS | Keychain (via the `security` CLI) |
| other | non-persistent in-memory fallback (the user re-enters each run) |

The vault is keyed by `credential_service` / `secret_name` from `InterfaceConfig`
(default `aiix` / `openai_api_key`). No third-party dependency is used; the key is
encrypted per-user by the OS. Resolution precedence for the effective key is:
explicit config (CLI flag) → stored vault key → the backend's own environment
adoption (`OPENAI_API_KEY`). A `SecretStore` may be injected into
`InterfaceProtocol` for tests.

## 8. How the CLI uses it

[src/aiix_cli/](../src/aiix_cli/) is now presentation-only (`renderer.py` +
`app.py`):

- `CliRenderer.render_item(BusItem)` turns each output-queue item into terminal
  text: `request`/`event` → the `--log` trace and Windows-console colors, `stream`
  → tool output, `response` → command/terminal/error text, `system` → chrome. The
  assistant reply, busy hint, and interrupted notice come from `event` items.
- `run_cli` builds an `EventBus` + `InterfaceProtocol(config, io=io)` and starts
  a **printer thread** that drains `io`'s output queue — the single consumer that
  removes the multi-thread print races. Input has two paths:
  - **Interactive terminal** (`_run_interactive`): a **prompt_toolkit**
    `PromptSession` under `patch_stdout()`. The printer's async output prints
    *above* a persistent `>> ` prompt, which is redrawn (with the user's in-progress
    text) below — so streamed output never clobbers the input line. This is what
    fixes the prompt/echo interleaving a raw `input()` can't. The `CliRenderer` runs
    in `simple=True` mode (ANSI, append-only logs, no Win32 cursor tricks) so it
    never fights prompt_toolkit for the terminal.
  - **Piped / non-tty / `--raw`** (`_run_batch`): a plain sequential `readline`
    loop; no line editor.
  - Both share `_serve`: read a line → `feed_input` → `process_next_input` → honor
    the `directive` (`quit` ends, `clear` clears). Processing is **serial** (one line
    at a time); a message's `send_message` is non-blocking so the prompt returns at
    once and the run streams above it. `Ctrl+C` calls `interrupt_run()`; `drain()`
    runs before exit and the printer's final drain flushes the last items.

So the CLI no longer parses commands itself — classification, `/commands`,
`!terminal`, and secrets all live in the layer. The CLI holds **no** transport,
subprocess, correlation, command-parsing, or secret code anymore; it only reads a
line and draws a result.

Flags: `--api_key <key>` seeds the key for this run; `--log[=raw|format]` prints
the backend wire traffic as an orange progress log; `--raw` prints the protocol's
**structured JSON** — every `handle_input` result (with its `status` / `message` /
`data` sections) plus each backend event and stream frame — indented, instead of
the rendered text. `--raw` is a direct visual check of the interface contract and
the wire; startup chrome is suppressed so the output stays pure JSON.

## 9. How the TUI will use it (future)

The TUI keeps its own presentation (Textual widgets) but replaces its private
`aiix_tui/client.py` with an `InterfaceProtocol` whose `EventBus` output queue a
widget loop drains (and whose input queue it feeds). That gets it the always-on
behavior (busy, mid-run stop) for free and removes the duplicated transport client. Until then the TUI runs on its own synchronous client
and this migration is tracked in [../task.md](../task.md). It also inherits the
persistent secret storage (§6) unchanged.

## 10. Boundary Rules

- frontends depend on `aiix_interface`, never on backend internals
- `aiix_interface` depends only on the shared wire-format helpers from the backend
- presentation never leaks into the layer; transport never leaks into a frontend
