# aiix TUI

## Purpose

The repository TUI is a one-session Textual frontend for aiix. It uses the same
optional language interface protocol as the CLI, so both frontends accept the
same conversation input, slash commands, local terminal commands, escapes, and
confirmation continuations.

The TUI is a wrapper around the reusable interface module:

- `AiixApp` owns widgets, keyboard input, session-modal and inline-interaction
  presentation, directives, and rendering.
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
aiix
```

For a provider-free local run:

```powershell
$env:AIIX_MODEL_BACKEND="mock"
aiix
```

To resume an existing conversation:

```powershell
aiix --load
```

After backend initialization, `--load` opens a modal session picker before the
composer is enabled. Sessions are ordered by `updated_at`, newest first. Each row
uses the format ` - <session name>  :  <last edit date>`. Sessions containing
direct tool-call history remain selectable even when they have no ordinary chat
messages.

Picker controls:

| Key | Behavior |
| --- | --- |
| `Up` / `Down` | move the selection cursor |
| `Enter` | load the highlighted session |
| `Escape` | cancel loading and start a new session |

Loading reactivates the same backend session rather than copying it. The TUI
restores its saved messages, title, agent area, model, usage metadata,
configuration, and durable interrupted or failed run outcomes. It asks
`InterfaceProtocol` to replay persisted inputs, structured responses, tool
lifecycle events, and subagent lifecycle events through the same render paths
used live. Reloaded history therefore retains its original prefixes, nesting,
and cyan/green/red status colors instead of being appended as unstyled text.
Subsequent turns append to that same durable session and use its prior
conversation as model context. Stored system messages remain available to the
backend but are not rendered as chat history.

Persisted tool and subagent progress is reconstructed after relaunch. Individual
stdout and stderr stream chunks remain transient and are not replayed separately;
their captured values stay available inside persisted tool results. A completed
assistant response is restored from durable message history; when a run ended
before one was saved, the history instead shows `run interrupted` or
`run failed`.

If no sessions are available, the TUI starts a new session and reports that in
the transcript.

`--api_key <value>` overrides the selected model's credential for the current
session. Otherwise, credential resolution is shared with the CLI and follows the
selected model's `credential_name`.

## Layout

The interface has four persistent regions:

```text
┌────────────── aiix / session context / version ──────────────┐
│                                                              │
│                    conversation history                      │
│ run> created workflow: name  wf_identifier                   │
│ workflow name flow:                                          │
│   Done        completed task                                 │
│   Running...  active task                                    │
│   Pending     future task                                    │
│                                                              │
├──────────────────────────────────────────────────────────────┤
│ > message composer (grows from one to four wrapped lines)    │
├──────────────────────────────────────────────────────────────┤
│ model | run status | usage       command candidates / help   │
└──────────────────────────────────────────────────────────────┘
```

The task flow is an ordinary keyed transcript entry, not a separate panel. Its first
snapshot is buffered until `workflow_create` completes, then inserted immediately
after `run> created workflow: <name>  <workflow_id>`; later snapshots replace that
same entry. The flow stays pinned as the final transcript entry, with subsequent
processing messages inserted directly above it.
`Done` is dark green, `Running...` is blinking orange, `Pending` is light blue, and
task names are white. The create progress entry includes only the workflow title and
does not print serialized graph arguments.
Successful `workflow_complete_node` request and completion lines are omitted because
the task-flow snapshot already reports the node result. Tool failures remain visible.

The header keeps the `aiix` identity and package version visible while its center
section updates with the session title and selected agent area. The history is
the flexible, scrolling region. The composer starts at one content line, wraps
long input, and grows through four visible content lines; longer values scroll
inside that four-line cap. Explicit newlines added with Shift+Enter participate in
the same sizing. The bottom assistant bar combines live model, run, token, and
cost state (`round ~$…` for the latest round, `session ~$…` for the session total)
plus the main agent's realized context (`ctx 45% (450k used, 550k left)`, updated
after every main-agent model call) with safe contextual input help. Typing a slash-command prefix shows
up to four matching command names; entered arguments are never echoed there.

Tool and subagent progress is written compactly into the conversation history;
there is no separate activity panel.

Transcript prefixes use hanging indentation. Automatically wrapped text and
explicit newlines align beneath the content after `aiix> `, `you> `, `sys> `,
`run> `, `runtime> `, `error: `, and `terminal> ` rather than returning to column zero. The
entries are reflowed with the same alignment when the terminal is resized.

Shell execution uses a `terminal> <command>` transcript entry followed by one
aligned live status line. The status is highlighted as `Running ...` while the
process is active and is replaced in place by `Success` or `Failed: <error>` when
the terminal result arrives. Lifecycle updates for the same tool `signature` never
accumulate as duplicate running, completed, and failed lines.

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
/runtime.list
/runtime.status <runtime_id>
/runtime.cancel <runtime_id>
/runtime.instruction <runtime_id> <message>
/runtime.watch [runtime_id|all]
/runtime.unwatch [runtime_id|all]
/debug.context.dump [file_path]
/debug.context.show
/debug.context.stop
/debug.memory.show
/debug.memory.stop
/debug.xlibrary.show
/debug.xlibrary.stop
/debug.history.dump [file_path]
/debug.dump [folder_path]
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
| `Ctrl+C` | copy selected composer, transcript, inspector, or header text to the OS clipboard |

Submitted values are retained in memory for the current TUI process. Repeated Up
presses walk backward from the newest input and stop at the oldest entry.

Text selected with the mouse in an output panel or the title/header can be
copied with `Ctrl+C`, as can the composer's editor selection. Standard editor
behavior needed to enter and revise text remains available inside the composer.
Output panels remain non-focusable: clicking or dragging there does not move
keyboard focus away from the composer, so subsequent typing still enters the
input panel while the output selection remains available to copy.

The editor caret is steady rather than blinking. The separate physical terminal
cursor remains hidden in application mode; the app reasserts that terminal state
after resize events because some Windows terminals restore the cursor while the
window is being resized.

## Frontend directives

An `InterfaceResponse.directive` is an explicit request for frontend behavior:

- `quit`: close the app;
- `clear`: clear the transcript and internal diagnostic buffer;
- `interact`: replace the composer with a numbered, default-deny interaction.

The inline picker reads only safe display metadata from `data.interaction`. It
returns the opaque interaction ID and a boolean to
`InterfaceProtocol.resolve_confirmation(id, accepted)`. The protocol retains the
deferred callback, so a `/secret.set` value never enters Textual widget state,
the event inspector, or the render response.

Malformed interaction metadata is rejected through the same resolution API.
Escape selects the declared safe default. Up/Down and Enter move and select the
arrow; a number selects the corresponding option directly.

Frontend-local command confirmation is separate from backend tool confirmation.
Its ID must never be sent as a `request.tool.confirm` signature.

## Rendering and interaction

The output worker drains both item types carried by the output plane:

- typed `Event` objects from orchestration;
- `RenderNotice` objects for local command responses, system chrome, and outgoing
  request traces.

The wrapper renders:

- `info.run.response` in the transcript;
- `signal.task_flow.updated` as a replaceable sequential-flow transcript entry;
- run/inference state in the status line;
- tool, subagent, and stream events as compact `run>` lines in the transcript;
- runtime query/control results and opt-in lifecycle updates as aligned
  `runtime>` entries;
- session title/area and usage metadata in header/status chrome;
- command and terminal results in the transcript;
- direct `/core.tool_call.*` input as a `you>` line before its result;
- errors and busy responses without taking over command parsing.

Assistant and subagent text is drawn through the shared output formatting layer
(`aiix_interface/output_format.py`), which folds characters the console font
cannot draw (for example U+2011 in `GPT‑5`) to ASCII. The history mirror keeps the
original text.

`/debug.history.dump [file_path]` exports this conversation panel as plain UTF-8
text. With no path it writes `chat.txt` in the current directory. The dump uses
an internal thread-safe mirror of transcript writes, preserving logical lines
without terminal-width wrapping or Rich styling.

`/debug.dump [folder_path]` exports the active session JSON, workspace
`config.json`, and the same transcript snapshot as `chat.txt` into one folder.
With no path, the folder is created in the current directory using the session ID
as its folder name.

The Composer remains live during a run. A second conversation request becomes an
instruction for the active Agent Runtime and is applied at its next safe
checkpoint. `/stop` and `Escape` route through the shared stop command, which
puts `request.run.stop` on the emergency plane. When no run is active, two quick
Escape presses clear the composer.

## Source layout

```text
src/aiix_tui/
  __init__.py
  app.py          # Textual wrapper, inline interactions, renderer, entry point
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
- the default-no `/secret.clear` inline picker and continuation result;
- a conversation turn rendered from `info.run.response`;
- clean app/orchestrator shutdown.

See [interface-protocol.md](interface-protocol.md) for the reusable language
module and [event-communication-contract.md](event-communication-contract.md) for
the backend seam.
