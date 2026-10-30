# aiix Language Interface Protocol

## 1. Purpose

`aiix_interface` is an optional, presentation-neutral frontend toolkit. It is not
the backend boundary and frontend developers are not required to use it. A
frontend may either compose this module or implement its own adapter directly
against the typed `EventContract` and its transport.

The module has two deliberately separate parts:

- `InterfaceProtocol` parses and executes the language accepted from a user:
  conversation text, shared `/commands`, local `!terminal` commands, and escapes.
- `GatewayClient` converts the resulting backend actions into typed `Event`
  requests on the shared `EventBus`, while owning correlation, session/run state,
  model selection, and credential handling.

This repository's CLI and TUI are thin wrappers around this module. They supply
their own input interaction and presentation while `InterfaceProtocol` and
`GatewayClient` supply the shared language and backend-client behavior. Other
frontends remain free to use the module, replace either part, or implement the
typed backend contract themselves.

### Current implementation map

This document describes the current in-process implementation:

| Source | Responsibility |
| --- | --- |
| [`aiix_interface/protocol.py`](../src/aiix_interface/protocol.py) | parser, dispatch, model-selection input state, pending confirmations |
| [`aiix_interface/commands.py`](../src/aiix_interface/commands.py) | response contract, hierarchical registry, built-in handlers, terminal execution |
| [`aiix_interface/gateway_client.py`](../src/aiix_interface/gateway_client.py) | typed backend events, session/run correlation, models, secrets |
| [`aiix_interface/config.py`](../src/aiix_interface/config.py) | workspace configuration and declared model/secret catalogs |
| [`aiix_interface/secrets.py`](../src/aiix_interface/secrets.py) | OS credential-vault adapters |
| [`aiix_cli/app.py`](../src/aiix_cli/app.py) | CLI wrapper: lifecycle, input, and directive handling |
| [`aiix_cli/renderer.py`](../src/aiix_cli/renderer.py) | CLI presentation only |
| [`aiix_tui/app.py`](../src/aiix_tui/app.py) | Textual wrapper: lifecycle, widgets, inline interactions, and typed-event rendering |

```mermaid
flowchart LR
    subgraph REFERENCES["Reference frontends in this repository"]
        CLI["CLI wrapper<br/>input + renderer"]
        TUI["TUI wrapper<br/>widgets"]
    end
    subgraph LAYER["Optional aiix_interface toolkit"]
        IP["InterfaceProtocol<br/>parser · commands · local execution"]
        GC["GatewayClient<br/>typed events · correlation · state"]
        CFG["InterfaceConfig<br/>customization"]
    end
    CUSTOM["Custom frontend adapter"]
    BUS["EventBus<br/>input · emergency · output"]
    BE["Orchestrator<br/>typed EventContract"]

    CLI -->|text| IP
    TUI -->|text| IP
    IP --> GC
    GC --> BUS
    CUSTOM -->|typed EventContract| BUS
    BUS --> BE
    CFG --> GC
```

## 2. The Split

The table below describes ownership when a frontend adopts `aiix_interface`.
Only the typed backend contract is the required integration boundary.

| Concern | Owner |
| --- | --- |
| Parse plain text, `/`, `!`, and escapes | `InterfaceProtocol` |
| Register and execute shared internal commands | `InterfaceProtocol` + `commands` |
| Execute local terminal commands | `InterfaceProtocol` + `commands` |
| Build typed backend `Event` requests | `GatewayClient` |
| Request correlation and active-run/session state | `GatewayClient` |
| Customizable settings and credential vault | `InterfaceConfig` / `GatewayClient` |
| Queue typed backend requests and output | `EventBus` |
| Turn responses/events into text, widgets, or colors | frontend |

The language protocol is frontend-neutral and imports no CLI or TUI presentation
code. Whether a frontend uses this toolkit or its own adapter, backend requests
cross the boundary only as typed objects from
`aiix.orchestration.event_contract`.

## 3. `InterfaceProtocol` API

Construct `InterfaceProtocol(GatewayClient(config, bus))`, then drive it through:

- `parse_input(text) -> ParsedInput` — classify text without executing it
- `handle_input(text) -> InterfaceResponse` — parse, execute, emit the structured
  response on the output plane, and return it
- `register_command(name, handler, summary="")` / `list_commands()` — extend or
  inspect the shared internal-command system
- `list_subcommands(parent)` — inspect direct children of a dotted command path
- `awaiting_model_selection` — presentation hint for the protocol-owned
  two-step `/model` flow
- `request_confirmation(...)` — create a safe deferred frontend action
- `resolve_confirmation(id, accepted)` — consume and resolve that action
- `client` — the composed `GatewayClient` for explicit lifecycle actions such as
  startup, shutdown, interrupt, and draining

`ParsedInput.kind` is one of `empty`, `conversation`, `internal_command`, or
`terminal_command`. A conversation dispatch calls `GatewayClient.send_message`,
which emits a typed `EventType.RUN_MESSAGE` with `RunMessage` payload. Built-in
and terminal commands remain local and therefore never enter the agent runtime.

### Composition and lifecycle

An in-process frontend composes the unit once per frontend session:

```python
import threading

from aiix.bootstrap import build_orchestrator
from aiix_interface import EventBus, GatewayClient, InterfaceConfig, InterfaceProtocol

config = InterfaceConfig.load()
config.ensure_workspace()

bus = EventBus()
orchestrator, _ = build_orchestrator(bus=bus)
client = GatewayClient(config, bus)
protocol = InterfaceProtocol(client)

backend_thread = threading.Thread(target=orchestrator.run_forever, daemon=True)
backend_thread.start()

# Blocking startup occurs before a renderer starts draining the output plane.
client.init_workspace()
client.create_session()

response = protocol.handle_input("hello")
```

After startup, exactly one frontend consumer should drain `bus.poll_output()`.
For every backend `Event` it renders, it calls `client.note_output(event)` so
`has_active_work()` and `drain()` remain accurate. On shutdown the frontend stops
its renderer, calls `bus.close_input()`, joins the orchestration thread, and drains
remaining output. The CLI implementation is the executable reference.

## 4. Input handling & structured responses

`handle_input(text)` is where the layer "parses input and maps it to commands,
function calls, etc." It classifies one line by its leading symbol and returns an
`InterfaceResponse` — a structured, JSON-serializable result a frontend renders.

Classification:

| Input | Meaning |
| --- | --- |
| plain text | a **conversation** message sent to the application core |
| `/parent[.subcommand] [args]` | an **internal command** (executed, or `UNKNOWN_COMMAND`) |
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
  "directive": "quit | clear | interact | null"
}
```

- `status` — machine-readable outcome (`code` values: `OK`, `DISPATCHED`,
  `UNKNOWN_COMMAND`, `COMMAND_FAILED`, `TERMINAL_ERROR`, `TERMINAL_TIMEOUT`, …)
- `message` — the human-facing content; a dumb renderer can just print `text`
- `data` — structured extras (e.g. a terminal command's `return_code`)
- `directive` — an optional frontend action (`quit`, `clear`, `interact`) that the
  protocol cannot perform itself; the frontend honors it

### Internal commands

A `CommandRegistry` maps normalized dotted paths to handlers and can enumerate a
parent's direct children. Built-ins: `/help`, `/stop`, `/status`, `/secret`,
`/secret.list`, `/secret.set`, `/secret.clear`, `/model`,
`/runtime`, `/runtime.list`, `/runtime.status`, `/runtime.cancel`,
`/runtime.instruction`, `/runtime.watch`, `/runtime.unwatch`, `/tool.confirm`,
`/core.list_tool_call`, `/debug.context.dump`, `/debug.history.dump`, `/reinit`, `/exit`
(+ `/quit`, `/q`), and `/clear`. Credential changes use the named `/secret.*`
family; there is no `/api` alias.
`/model` lists `core.models` and accepts either `/model <number-or-name>` or a
number on the next input line. A successful selection updates the active session
and atomically saves `core.agent.model` in the workspace `config.json`, so future
CLI/TUI launches keep the selection. Each catalog entry also selects a protocol
adapter and credential name. The catalog is authoritative: stale copies on
persisted agents are synchronized when the backend starts and never act as
adapter aliases.
adapter: `openai_chat_completion`, `openai_response`, or `anthropic`. `/exit` and
`/clear` carry a `directive`; the rest map to layer actions (`/reinit` recreates
the `.aiix` workspace — see §6). Frontends add their own with `register_command`,
so the command set is the single seam where UI- or plugin-defined commands plug in.

`/secret` prints help for its command family. `/secret.list` lists configured
credential names and set/not-set status. `/secret.set <item_name> <value>` sets a
new value immediately but requests confirmation before overwriting an existing
one. `/secret.clear <item_name>` always requests confirmation.

`/core.list_tool_call` lists every tool registered in the core execution
registry, including positional command signatures and JSON input schemas. This
direct command surface is intentionally broader than any individual model
agent's inference-time tools and does not modify session state.

`/core.tool_call.<tool_name> <arg1> <arg2> ...` is a dynamic command family.
`<tool_name>` may be any entry in `/core.list_tool_call`; otherwise dispatch uses
the normal `UNKNOWN_COMMAND` response. Positional arguments map to required
schema properties first and then optional properties in declaration order.

The `/runtime.*` family is asynchronous because the frontend renderer already
owns the output plane during interactive use. Each handler returns
`RUNTIME_REQUESTED` with a `request_id`; the typed, correlated runtime catalog,
status, control, or subscription event renders afterward. Runtime identity and
session ownership are validated by the backend `RuntimeRouter`. `/runtime.cancel`
cancels current work without closing a session-lifetime host. Only the main Agent
Runtime accepts `/runtime.instruction`; it reports `queued`, followed by `applied`
or `rejected`. `/runtime.watch all` or `/runtime.watch <runtime_id>` opts into
uncorrelated lifecycle updates; `/runtime.unwatch` removes the subscription.
Quoted strings preserve spaces, while integer, number, boolean, null, array,
object, and enum values are schema-coerced before execution.

Direct calls bypass the invoking agent's model loop and messages, but are
durably stored in the session's `command_tool_calls`. A direct `call_subagent`
stores its nested agent and transcript in the same session and links the
agent to the command-call record. Successful and failed handlers return
`TOOL_CALL_COMPLETED` and `TOOL_CALL_FAILED`, respectively. Direct calls are
rejected while an agent run is active.

`/debug.context.dump [file_path]` regenerates one provider-neutral
`CanonicalInferenceContext` for every agent in the active session and writes
them as a formatted top-level JSON array without calling the model or modifying
the session. Each item contains that agent's origin, target, ordered
instructions, isolated messages, available tools, and inference options. The
dump contains no provider request, provider context, or extra inspection
envelope. A relative path is resolved from the frontend's current working
directory. If omitted, the command writes `ctx.json` there.

`/debug.history.dump [file_path]` writes a plain-text snapshot of the
conversation panel. The reference TUI supplies a thread-safe history provider
that includes user, assistant, system, error, terminal, and progress lines. A
relative path is resolved from the frontend's current working directory. If
omitted, the command writes `chat.txt` there; parent directories are created for
an explicit path. The successful dump response is displayed after the snapshot
and therefore is not included in the file it just created.

`/debug.dump [folder_path]` creates a self-contained diagnostic folder containing
the active session file (`<session_id>.json`), the workspace `config.json`, and
the same plain-text `chat.txt` snapshot produced by `/debug.history.dump`. An
explicit argument names the folder itself and its parent directories are created.
If omitted, the folder is created in the frontend's current working directory
using the session ID as its name. Existing files with those names are atomically
replaced.

### Confirmation continuation contract

A command that needs user approval returns an ordinary `InterfaceResponse` with
`status.code: "CONFIRMATION_REQUIRED"`, `directive: "interact"`, and:

```json
{
  "interaction": {
    "id": "confirm_...",
    "action": "secret.set",
    "item_name": "claude_api_key",
    "prompt": "Secret 'claude_api_key' already has a value. Overwrite it?",
    "options": [
      {"value": "approve", "label": "approve", "requires_direction": false},
      {"value": "reject", "label": "deny", "requires_direction": false}
    ],
    "default": "reject",
    "direction_prompt": "Your direction:"
  }
}
```

The protocol retains the deferred callback in memory. Raw secret values never
appear in this response, its `input`, logs, or renderer queue. A frontend displays
the prompt and calls `resolve_confirmation(id, accepted)`. The method consumes the
continuation, executes it only when accepted, and emits the final
`InterfaceResponse`. The CLI and reference TUI render the same numbered,
default-deny options over the shared `UserInteraction` contract.

#### Why the confirmation has an ID

An ID is not required for a permanently synchronous CLI that can guarantee
exactly one pending question. The shared protocol does not impose that
restriction: a TUI may leave an interaction open while other output arrives, plugins may
request independent confirmations, and a future transport bridge may deliver a
decision later.

The opaque ID correlates the decision with the exact deferred operation. In the
current implementation it is:

- generated by the protocol, never by the frontend
- local to one `InterfaceProtocol` instance
- consumed once; a repeated or unknown ID returns `UNKNOWN_CONFIRMATION`
- safe to expose because it contains neither the secret nor command arguments

It is a continuation handle, not proof that a user is authorized. A future remote
transport must still authenticate its client and scope requests appropriately.
Removing the ID would require a strict one-pending-confirmation invariant and a
`resolve_latest_confirmation(bool)` API; that would unnecessarily constrain the
reference TUI and any third-party frontend that adopts this module.

#### Wrapper obligations when adopting `InterfaceProtocol`

When `directive == "interact"`, a wrapper using this module must:

1. Read `data.interaction`; do not infer approval requirements from message text.
2. Present the ordered options and the provided safe default (`"reject"` today).
3. Call `resolve_confirmation(id, accepted)` exactly once.
4. Process the final response/directive. Render it either from the output queue or
   directly, never through both paths.
5. Reject safely if the directive or interaction data is unsupported or malformed.

The frontend must not resend the original command after approval—that would parse
and schedule a second operation. It resolves the retained continuation instead.
The confirmation ID must also not be sent as backend
`request.tool.confirm`; frontend-local command confirmation and paused backend
tool confirmation are separate flows.

When `signal.tool.call_requested` has `requires_confirmation: true`, the backend
has already persisted a pending interaction. Both frontends build the shared
`UserInteraction` options `approve`, `deny`, and `others`. The TUI replaces its
composer with an inline numbered picker; Up/Down plus Enter or a number selects an
option. Selecting `others` opens a direction composer. The CLI renders the same
numbered options. Both ultimately call
`GatewayClient.confirm_tool(signature, "approve"|"reject", rejection_reason)`.
The direct CLI command remains available as
`/tool.confirm <signature> <approve|reject> [reason]`.

`others` is a rejection, not a failed result containing the user's text. The
persisted tool result has the generic error `User rejected the tool call request.`
and the optional direction is appended as a separate user-role conversation
message with `origin=user_rejection`. The first valid reply wins; stale or unknown
replies render a correlated backend error.

Minimal frontend handling:

```python
response = protocol.handle_input(user_text)

if response.directive == "interact":
    interaction = UserInteraction.from_dict(response.data["interaction"])
    option = ui.choose(interaction)
    accepted = option.value == "approve"
    response = protocol.resolve_confirmation(
        interaction.interaction_id,
        accepted,
    )

ui.apply_directive(response.directive)
```

#### Adding a command family

Dotted names are registered directly. The registry exposes direct children so a
parent handler can generate help:

```python
from aiix_interface.commands import command_response


def show_cache_help(ctx):
    children = ctx.protocol.list_subcommands("cache")
    text = "\n".join(f"/{item.name} - {item.summary}" for item in children)
    return command_response(ctx.raw_input, text)


protocol.register_command("cache", show_cache_help, "Show cache commands.")
protocol.register_command("cache.list", list_cache, "List cache entries.")
protocol.register_command("cache.clear", clear_cache, "Clear the cache.")
```

Handlers that defer sensitive work should call `request_confirmation` and keep
the sensitive value only inside `on_confirm`. They must pass a redacted
`raw_input`, prompt, and metadata because all three enter the frontend response
contract.

## 5. `EventBus`

`EventBus` is the queue-based conduit between `GatewayClient`, the orchestrator,
and frontend renderers. `InterfaceProtocol` emits its structured local response to
the output plane after handling each line.

**Output queue** — a frontend drains it with `poll_output(block, timeout)` or
`drain_output()`. Items are:

- typed backend `Event` objects (`signal.*`, `info.*`, and `stream.chunk`)
- frontend-local `RenderNotice` objects:
  - `request` — an outgoing typed event included for trace/inspection
  - `input` — a replayed input item that follows the normal frontend input
    renderer
  - `response` — an `InterfaceResponse.to_dict()` from `handle_input` or
    `resolve_confirmation`
  - `system` — frontend chrome text
  - `closed` — the orchestration loop closed unexpectedly

**Input queue** — `GatewayClient` submits typed backend `Event` objects. User text
does not enter this queue; it is parsed first by `InterfaceProtocol.handle_input`.
Interrupt events use the emergency queue.

Why a queue and not push-callbacks: with a single output queue drained by one
consumer, output does not race between orchestrator workers and frontend-local
responses. Blocking startup calls complete before the frontend renderer begins
draining the output plane.

Message types a frontend typically renders (contract in
[event-communication-contract.md](event-communication-contract.md)):
`info.run.response`
(`final` / `interrupted`), `signal.busy`, `signal.error`, `signal.run.status`,
`signal.agent.inference`, `signal.memory.integration`, `signal.agent.instruction`,
`signal.tool.*`,
`signal.subagent.*`, `info.runtime.catalog`, `info.runtime.status`, and
`signal.runtime.*`. A message sent while the main agent runtime is active is an
instruction: `queued` is progress, and `applied`/`rejected` clears that frontend
request from `GatewayClient`'s in-flight set without a separate assistant reply.

### Session replay

`InterfaceProtocol.replay_session(restored)` converts a resumed session payload
into a chronological list of the same output items used during live operation.
It emits `input` and `response` notices for persisted direct commands and typed
`info.run.response`, `signal.tool.*`, and `signal.subagent.*` events for persisted
agent activity. Frontends feed those items through their ordinary renderers;
they must not maintain a second plain-text history formatter. This preserves the
same prefixes, nesting, colors, and failure presentation after reload.

## 6. `InterfaceConfig` and the `.aiix` workspace

### The workspace

The layer keeps everything for a user in one **`.aiix` workspace** folder.
`InterfaceConfig.ensure_workspace()` creates it before orchestration starts:

```text
.aiix/
  config.json     # interface + session settings (this section)
  sessions/       # backend session data — the restorable state (see below)
  temp/           # scratch / temp files
```

The workspace is `~/.aiix` by default, or `$AIIX_HOME` when set (tests point that
at a temp dir so they never touch the real home). Its paths are passed into the
in-process orchestration services:

- `AIIX_WORKSPACE` = the workspace root
- `AIIX_DATA_ROOT` = `<workspace>/sessions` — where the backend persists sessions
  and messages (so a session can be restored later)
- `AIIX_TEMP_DIR` = `<workspace>/temp`

`config.json` combines the backend-owned default `core` section with the
frontend-owned defaults in
[src/aiix_interface/default_config.json](../src/aiix_interface/default_config.json).
It is written only when absent, so user edits are not overwritten.

The `/reinit` command routes through `InterfaceProtocol` to
`GatewayClient.reinitialize_workspace()`. It re-creates missing folders and resets
`config.json` to the combined factory configuration. Existing session data under
`sessions/` is left untouched.

### Settings resolution

`InterfaceConfig` resolves settings with a clear precedence (later wins):

1. built-in defaults
2. `<workspace>/config.json`
3. environment (`OPENAI_API_KEY` or `ANTHROPIC_API_KEY`, selected by model)
4. explicit overrides from the frontend (CLI flags, TUI options)

Fields: `workspace` (the `.aiix` folder; derived `config_path` / `sessions_dir` /
`temp_dir`), `develop_mode`, `suppress_tool_output`, `tool_call_policy`
(interface behavior — see below), `api_key` (seeded into the backend secret
store, never persisted by the backend), `secret_name` /
`credential_name` / `credential_service` / `use_credential_store` (persistent
secret storage, see §7),
and `request_timeout` / `drain_timeout`.

`config.json` **holds no individual session state** — session settings
(`session_config` / `session_title`) are set programmatically. The
`core.agent.model` value is the persisted default for newly launched frontend
sessions and is updated by `/model`. Its `cli` section holds interface behavior.
`develop_mode` turns on the protocol trace log by default (the CLI renders it as
if `--log` were passed; an explicit `--log` still wins). Under `cli.setup`,
`suppress_tool_output` removes tool stdout/stderr `stream.chunk` events from the
frontend-visible output while retaining tool running, finished, and failed
lifecycle events. Local `!terminal` output is unaffected. `tool_call_policy`
records the frontend tool-call handling mode; `auto` is the current default.

`config.json` shape (all optional; unknown keys ignored):

```json
{
  "cli": {
    "develop_mode": false,
    "setup": {
      "suppress_tool_output": true,
      "tool_call_policy": "auto"
    }
  },
  "secrets": {
    "openai_api_key": { "type": "PAT", "use_credential_store": true },
    "claude_api_key": { "type": "PAT", "use_credential_store": true }
  }
}
```

## 7. Secrets (persistent, OS-native)

The backend keeps API keys only in process memory and never writes them to disk
(spec §7.8). That is correct, but it would force the user to re-enter the key on
every launch. The interface layer closes that gap on the **client** side with
`aiix_interface.secrets`.

Flow:

1. The user enters a key once with
   `/secret.set <credential_name> <value>` (or an equivalent frontend field).
   `set_secret` forwards it to the backend **and** saves it to the OS credential
   vault.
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
(`aiix` plus the selected model's `openai_api_key` or `claude_api_key`). No
third-party dependency is used; the key is encrypted per-user by the OS.
Resolution precedence for the effective key is: explicit config (CLI flag) →
stored vault key → the backend's own environment adoption (`OPENAI_API_KEY` or
`ANTHROPIC_API_KEY`). A `SecretStore` may be injected into `GatewayClient` for
tests.

## 8. How the CLI uses it

[src/aiix_cli/](../src/aiix_cli/) is now presentation-only (`renderer.py` +
`app.py`):

- `CliRenderer.render_item(BusItem)` turns each output-queue item into terminal
  text: `request`/`event` → the `--log` trace and Windows-console colors, `stream`
  → tool output, `response` → command/terminal/error text, `system` → chrome. The
  assistant reply, instruction lifecycle, busy hint for incompatible operations,
  and interrupted notice come from `event` items.
- `run_cli` builds an `EventBus`, `GatewayClient(config, bus)`, and
  `InterfaceProtocol(client)`, then starts a **printer thread** that drains the
  bus output queue. Input has two paths:
  - **Interactive terminal** (`_run_interactive`): a **prompt_toolkit**
    `PromptSession` under `patch_stdout()`. The printer's async output prints
    *above* a persistent `>> ` prompt, which is redrawn (with the user's in-progress
    text) below — so streamed output never clobbers the input line. This is what
    fixes the prompt/echo interleaving a raw `input()` can't. The `CliRenderer` runs
    in `simple=True` mode (ANSI, append-only logs, no Win32 cursor tricks) so it
    never fights prompt_toolkit for the terminal.
  - **Piped / non-tty / `--raw`** (`_run_batch`): a plain sequential `readline`
    loop; no line editor.
  - Both share `_serve`: read a line → `protocol.handle_input(line)` → honor the
    response `directive` (`quit` ends, `clear` clears, `interact` opens a numbered
    continuation prompt). Processing is **serial**
    (one line at a time); backend message dispatch is non-blocking so the prompt
    returns at once and the run streams above it. `Escape` interrupts an active
    run without submitting or modifying the current input line; `Ctrl+C` retains
    the same interrupt behavior. `client.drain()` runs before exit.

So the CLI wrapper no longer parses commands itself — classification,
`/commands`, `!terminal`, and secrets all live in the composed toolkit. The CLI
wrapper holds no correlation, command-parsing, terminal-execution, or secret
code; it only reads a line, honors frontend directives, and draws output.

Flags: `--api_key <key>` seeds the key for this run; `--log[=raw|format]` prints
the backend wire traffic as an orange progress log; `--raw` prints the protocol's
**structured JSON** — every `handle_input` result (with its `status` / `message` /
`data` sections) plus each backend event and stream frame — indented, instead of
the rendered text. `--raw` is a direct visual check of the interface contract and
the wire; startup chrome is suppressed so the output stays pure JSON.

## 9. How the reference TUI composes it

The repository TUI keeps its own Textual widgets but constructs the same
`GatewayClient(config, bus)` + `InterfaceProtocol(client)` pair. Its Composer
calls `handle_input`, and one worker drains the bus output plane into transcript,
activity, status, and inspector widgets. It honors `quit` and `clear` directives
directly and renders `interact` as a default-deny inline picker before calling
`resolve_confirmation(id, accepted)`.

This gives the TUI the shared dotted command language, model-selection state,
terminal execution, busy/interrupt behavior, and credential handling without a
private parser or stdio client. `Escape` routes through the shared `/stop`
command, while `Ctrl+C` copies selected composer, output-panel, or header text
to the operating-system clipboard. See [tui.md](tui.md) for its wrapper
lifecycle and rendering behavior.

## 10. Boundary Rules

- every frontend integration depends on the typed `EventContract`, never on
  backend internals
- this repository's CLI/TUI wrappers compose `aiix_interface`; third-party
  frontends may compose it or provide their own contract adapter
- when used, the language protocol produces backend work only through
  `GatewayClient`
- presentation never leaks into the protocol; reference-wrapper parsing stays in
  the composed protocol

## 11. Verification

- [`scripts/test_interface_input.py`](../scripts/test_interface_input.py) covers
  parsing, dotted registration, typed-event dispatch, secret commands,
  confirmation acceptance/rejection, and response redaction.
- [`scripts/test_cli_prompt.py`](../scripts/test_cli_prompt.py) drives the real CLI
  prompt path and verifies the numbered continuation without renderer leakage.
- [`scripts/test_model_selection.py`](../scripts/test_model_selection.py) covers
  the protocol-owned two-step `/model` input state.
- [`scripts/test_tui_interface.py`](../scripts/test_tui_interface.py) runs the
  Textual app headlessly and covers shared commands, terminal execution,
  inline interaction resolution, chat rendering, and shutdown.
- [`scripts/test_tool_confirmation.py`](../scripts/test_tool_confirmation.py)
  covers backend pause/resume, approve, reject, stale replies, and cancellation.
- [smoke-test.md](smoke-test.md) lists the commands for focused and full runs.
