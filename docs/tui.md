# aiix TUI

## Purpose

The repository TUI is a one-session Textual frontend for aiix. It uses the same
optional language interface protocol as the CLI, so both frontends accept the
same conversation input, slash commands, local terminal commands, escapes, and
confirmation continuations.

The TUI is a wrapper around the reusable interface module:

- `AiixApp` owns widgets, keyboard input, modal presentation, directives, and
  rendering.
- `InterfaceProtocol` owns input parsing, dotted commands, terminal execution,
  model-selection input state, and deferred command confirmations.
- `GatewayClient` owns typed request construction, correlation, frontend-side
  session/run state, model selection, and credential access.
- `EventBus` is the in-process typed conduit to the orchestrator.

`aiix_interface` remains optional for third-party frontends. A different
frontend may implement its own adapter directly against the event communication
contract. The composition documented here is the reference TUI supplied by this
repository.

## Run

Install the optional Textual dependency and start the TUI:

```powershell
python -m pip install -e ".[tui]"
aiix-tui
```

For a provider-free local run:

```powershell
$env:AIIX_MODEL_BACKEND="mock"
aiix-tui
```

To resume an existing conversation:

```powershell
aiix-tui --load
```

After backend initialization, `--load` opens a modal session picker before the
composer is enabled. Sessions are ordered by `updated_at`, newest first. Each row
uses the format ` - <session name>  :  <last edit date>`. Internal subagent
sessions and sessions with no visible user or assistant messages are omitted.

Picker controls:

| Key | Behavior |
| --- | --- |
| `Up` / `Down` | move the selection cursor |
| `Enter` | load the highlighted session |
| `Escape` | cancel loading and start a new session |

Loading reactivates the same backend session rather than copying it. The TUI
restores its saved user and assistant messages, session title, agent category,
model, usage metadata, session configuration, and durable interrupted or failed
run outcomes. Subsequent turns append to that same durable session and use its
prior conversation as model context. Stored system/runtime messages remain
available to the backend but are not rendered as chat history.

Live tool stdout, stderr, and progress notices are transient presentation output,
so they are not reconstructed after relaunch. A completed assistant response is
restored from the durable message history; when a run ended before one was saved,
the history instead shows `run interrupted` or `run failed`.

If no sessions are available, the TUI starts a new session and reports that in
the transcript.

`--api_key <value>` overrides the selected model's credential for the current
session. Otherwise, credential resolution is shared with the CLI and follows the
selected model's `credential_name`.

## Layout

The interface is arranged as four persistent regions:

```text
┌────────────── aiix / session context / version ──────────────┐
│                                                              │
│                    conversation history                      │
│                                                              │
├──────────────────────────────────────────────────────────────┤
│ > message composer (grows from one to four wrapped lines)    │
├──────────────────────────────────────────────────────────────┤
│ model | run status | usage       command candidates / help   │
└──────────────────────────────────────────────────────────────┘
```

The header keeps the `aiix` identity and package version visible while its center
section updates with the session title and selected agent category. The history is
the flexible, scrolling region. The composer starts at one content line, wraps
long input, and grows through four visible content lines; longer values scroll
inside that four-line cap. Explicit newlines added with Shift+Enter participate in
the same sizing. The bottom assistant bar combines live model, run, token, and
cost state with safe contextual input help. Typing a slash-command prefix shows
up to four matching command names; entered arguments are never echoed there.

Tool and subagent progress is written compactly into the conversation history;
there is no separate activity panel.

When `cli.setup.suppress_tool_output` is `true` (the default), raw tool stdout and
stderr are hidden while running, finished, and failed lifecycle notices remain
visible. Setting it to `false` restores the streamed output lines.

## Composition

```mermaid
flowchart LR
    TUI["TUI wrapper<br/>widgets + directives + rendering"]
    IP["InterfaceProtocol<br/>input + commands + continuations"]
    GC["GatewayClient<br/>typed requests + correlation"]
    BUS["EventBus<br/>input + emergency + output"]
    ORCH["Orchestrator"]

    TUI -->|text| IP
    IP --> GC
    GC --> BUS
    BUS <--> ORCH
    BUS -->|Event / RenderNotice| TUI
```

On startup, `AiixApp`:

1. loads `InterfaceConfig` and prepares the `.aiix` workspace;
2. constructs one shared `EventBus`, orchestrator, `GatewayClient`, and
   `InterfaceProtocol`;
3. starts the orchestrator on a daemon thread;
4. performs the blocking workspace/status/session/secret handshake before any
   output consumer starts;
5. turns the connection worker into the single output-plane consumer.

The consumer calls `GatewayClient.note_output(event)` before scheduling the event
for Textual rendering. This keeps `has_active_work()` consistent with what the
user has actually seen.

On shutdown, the wrapper interrupts active work, requests session stop, closes
the bus input plane, and briefly joins the orchestrator thread.

## Shared input language

The Composer sends every non-empty submitted value to
`InterfaceProtocol.handle_input`.
The TUI does not implement a private command parser.

| Input | Behavior |
| --- | --- |
| `hello` | dispatch a conversation turn |
| `/help` | show the shared command registry |
| `/parent.subcommand` | execute a dotted command |
| `!python --version` | run a local terminal command with detached stdin |
| `//literal` | send a conversation beginning with `/` |
| `!!literal` | send a conversation beginning with `!` |

The current shared command set includes:

```text
/help
/status
/stop
/model [number-or-name]
/debug.context.dump [file_path]
/secret
/secret.list
/secret.set <item_name> <value>
/secret.clear <item_name>
/reinit
/clear
/q, /quit, /exit
```

`/api` is not part of the registry.

`/model` without an argument enters protocol-owned selection mode. The next
unescaped conversation-shaped input selects a model, while `//...` remains a
literal conversation. The TUI reads `awaiting_model_selection` only to decide
whether that line should be echoed as a user chat message; selection semantics
remain in the protocol.

## Composer keys

The TUI-specific keyboard contract is:

| Key | Behavior |
| --- | --- |
| `Escape` | interrupt the active conversation |
| `Escape`, `Escape` | clear the composer when no conversation is active |
| `Up` | retrieve older submitted input, including commands and conversations |
| `Enter` | submit the complete composer value |
| `Shift+Enter` | insert a newline without submitting |

Submitted values are retained in memory for the current TUI process. Repeated Up
presses walk backward from the newest input and stop at the oldest entry.

There are no other app-level TUI hotkeys. Standard editor behavior needed to
enter and revise text remains available inside the composer.

## Frontend directives

An `InterfaceResponse.directive` is an explicit request for frontend behavior:

- `quit`: close the app;
- `clear`: clear the transcript and internal diagnostic buffer;
- `confirm`: open a default-no confirmation modal.

The modal reads only safe display metadata from `data.confirmation`. It returns
the opaque confirmation ID and a boolean to
`InterfaceProtocol.resolve_confirmation(id, accepted)`. The protocol retains the
deferred callback, so a `/secret.set` value never enters Textual widget state,
the event inspector, or the render response.

Malformed confirmation metadata is rejected through the same resolution API.
Escape and the focused **No** button both reject the operation.

Frontend-local command confirmation is separate from backend tool confirmation.
Its ID must never be sent as a `request.tool.confirm` or `tool_call_id`.

## Rendering and interaction

The output worker drains both item types carried by the output plane:

- typed `Event` objects from orchestration;
- `RenderNotice` objects for local command responses, system chrome, and outgoing
  request traces.

The wrapper renders:

- `info.run.response` in the transcript;
- run/inference state in the status line;
- tool, subagent, and stream events as compact `run>` lines in the transcript;
- session title/category and usage metadata in header/status chrome;
- command and terminal results in the transcript;
- errors and busy responses without taking over command parsing.

The Composer remains live during a run. A second conversation request receives
the backend's normal busy response. `/stop` and `Escape` route through the shared
stop command, which puts `request.run.stop` on the emergency plane. When no run
is active, two quick Escape presses clear the composer.

## Source layout

```text
src/aiix_tui/
  __init__.py
  app.py          # Textual wrapper, confirmation modal, renderer, entry point
```

The obsolete private framed-stdio client was removed when the TUI adopted the
shared in-process composition. A future separate-process UI should add a transport
bridge for the same event contract rather than reintroducing frontend-specific
command semantics.

## Verification

Run the headless TUI integration smoke test:

```powershell
python scripts/test_tui_interface.py
```

It starts the real Textual app against the mock model backend and checks:

- startup through `EventBus` and `GatewayClient`;
- `--load` newest-first ordering, picker navigation, completed history
  restoration, interrupted-run restoration, and continued persistence in the
  selected session;
- `/help` and `/secret.list`;
- local `!` command output;
- multiline input, wrapped height capping, and submitted-input history;
- idle double-Escape clearing and active-run Escape interruption;
- the default-no `/secret.clear` modal and continuation result;
- a conversation turn rendered from `info.run.response`;
- clean app/orchestrator shutdown.

See [interface-protocol.md](interface-protocol.md) for the reusable language
module and [event-communication-contract.md](event-communication-contract.md) for
the backend seam.
