# aiix TUI Design (Draft)

## 1. Purpose

A Terminal User Interface (TUI) frontend for `aiix`.

`aiix` today is backend-first with a thin CLI wrapper
([src/aiix_cli/](../src/aiix_cli/)). The TUI gives it a real terminal chat
experience while keeping a clean split: **the TUI wrapper owns presentation,
composes the optional `aiix_interface` module, and reaches the backend only
through the typed `EventContract`.**

This design starts from the smallest thing that works and adds one layer at a
time. Each stage is usable on its own.

Scope: **one session at a time.** Multi-session (a sidebar to list and switch
between conversations) is out of scope for now. The TUI opens exactly one backend
session and lives in it.

Status: `draft`. **Stages 1–4 are implemented** in `src/aiix_tui/`; Stage 5 is
blocked on the backend (see below).

The implemented TUI still uses its earlier framed-stdio `BackendClient`. Migrating
that client to the wrapper + `InterfaceProtocol` + `GatewayClient` composition
defined here remains implementation work; the architecture below is the target
for this repository's TUI.

Run it:

```powershell
python -m pip install -e ".[tui]"
aiix-tui                       # needs an OpenAI key: --api_key=... or OPENAI_API_KEY
$env:AIIX_MODEL_BACKEND="mock"; aiix-tui   # no key needed, echoes a mock reply
```

## 2. The Reference Composition

The TUI architecture in this repository is **wrapper + interface protocol**.

- The wrapper owns widgets, input collection, directive handling, and rendering.
- It composes `InterfaceProtocol` for text parsing, commands, local execution,
  and command confirmation.
- It composes `GatewayClient` for typed requests, correlation, and frontend-side
  session/run state.
- It **never** imports `aiix.runtime`, `aiix.application`, `aiix.storage`, etc.
- The backend stays the authority for sessions, runs, models, tools, and secrets.

`aiix_interface` is reusable, not mandatory. Another frontend may choose a
different parser/client and integrate directly with the same typed backend
contract. This document specifically describes the reference TUI composition
used by this project.

```mermaid
flowchart LR
    TUI["TUI wrapper<br/>widgets + rendering"] --> IP["InterfaceProtocol"]
    IP --> GC["GatewayClient"]
    GC --> BUS["EventBus<br/>typed EventContract"]
    BUS --> BE["aiix orchestrator"]
```

The stable frontend/backend seam is the typed contract. The interface protocol is
one reusable frontend-side implementation above that seam.

## 3. Technology

**Textual** (async, widget-based, works on Windows/macOS/Linux, renders markdown
and code via Rich, has a headless test driver). Its async loop is the key reason:
backend frames can stream into the UI while the input box stays live — something
the current blocking CLI loop can't do.

Installed behind an optional extra so the backend install stays lean:

```toml
[project.optional-dependencies]
tui = ["textual>=0.60"]

[project.scripts]
aiix-tui = "aiix_tui.app:main"
```

## 4. Build Order

Five stages. Each one adds a single layer and stays runnable.

```mermaid
flowchart LR
    S1["1. Chat"] --> S2["2. Live activity"] --> S3["3. Session info"] --> S4["4. Inspector"] --> S5["5. Confirm/resume"]
```

Two concerns cut across the stages: configuration (§6) and slash commands (§7).
A minimal config load exists from Stage 1; the full `~/.aiix/` folder,
`/configure`, and the rest of the slash-command set fill in through Stages 1–3.
Shared secret handling and frontend-local confirmation are described in §8.

### Stage 1 — Chat (the whole thing in one file) — ✅ implemented

The minimum viable TUI: one session, send a message, see the reply.

- Compose `EventBus`, `GatewayClient`, and `InterfaceProtocol`, then run
  `status_check` and `session.create`.
- Reuse `GatewayClient` credential loading and the shared `/secret.*` commands
  rather than implementing TUI-specific secret storage (§8).
- Screen = transcript (scrollable) + input box.
- Send `request.run.message`; show the assistant text from `info.run.response`.
- Ignore every other event for now (tolerated and dropped).

```text
┌ aiix ───────────────────────────────────────────┐
│ you>  what's my python version?                  │
│ aiix> You're on Python 3.14.4.                   │
│                                                  │
├──────────────────────────────────────────────────┤
│ you> ▏                                          │
└──────────────────────────────────────────────────┘
```

Files: one module, `aiix_tui/app.py`. Reuse the framing helpers; no new layers.

### Stage 2 — Live activity — ✅ implemented

Now show what the agent is doing while it works, instead of just the final reply.

- Stream each backend frame to the UI (via a worker) instead of blocking on the reply.
- Add a **status line**: run status (`running`/`completed`) and agent-inference
  phases (`thinking...`) from `signal.run.status` / `signal.agent.inference`.
- Add an **activity panel** for tool events (`signal.tool.*`), subagent brackets,
  and their streamed stdout/stderr (`text/plain` frames).
- **Stop-run now available:** the backend loop is concurrent (spec §6.2.1), so
  `request.run.stop` is serviced mid-run. `[^c]` can send it while a run streams;
  the run ends with `signal.run.status` = `interrupted` and an `interrupted`
  `info.run.response`. Sending a new message while a run is active gets
  `signal.busy` back (contract §7.2.1) — keep the composer live and surface that
  as a soft "still working…" hint.

```text
┌ aiix ───────────────────────────────────────────┐
│ you>  what's my python version?                  │
│ aiix> You're on Python 3.14.4.                   │
│ ┌ activity ──────────────────────────────────┐  │
│ │ ⚙ shell  python --version   done (exit 0)   │  │
│ │   stdout: Python 3.14.4                     │  │
│ └─────────────────────────────────────────────┘  │
├──────────────────────────────────────────────────┤
│ you> ▏                                            │
├──────────────────────────────────────────────────┤
│ gpt-4.1-mini · running… · [^c] stop              │
└──────────────────────────────────────────────────┘
```

This is where the internal split first appears: a **reader** (frames in) and the
**widgets** (render). Nothing more elaborate than that yet.

### Stage 3 — Session info — ✅ implemented

Still one session — just surface what the backend knows about it.

- Add a header showing the backend-assigned title and agent category. Handle
  `signal.session.updated` to replace the provisional title when triage renames it.
- Add a status bar with tokens + estimated cost from `conversation_status`.
- Optionally a small config modal for `session_config` (provider/model) at startup.

```text
┌ aiix · Check Python Version · [coding_asst] ───────────────┐
│ you>  what's my python version?                            │
│ aiix> You're on Python 3.14.4.                             │
│ ┌ activity ─────────────────────────────────────────────┐ │
│ │ ⚙ shell  python --version   done (exit 0)             │ │
│ └───────────────────────────────────────────────────────┘ │
├─────────────────────────────────────────────────────────────┤
│ you> ▏                                                      │
├─────────────────────────────────────────────────────────────┤
│ gpt-4.1-mini · completed · 39 tok · ~$0.00003 · [enter] send│
└─────────────────────────────────────────────────────────────┘
```

Subagent nesting also lands here: inner events whose `session_id` matches a
started subagent group under the delegating tool call (contract §7.12).

### Stage 4 — Inspector — ✅ implemented

A debug overlay for the seam.

- `Ctrl+L` toggles a panel showing every wire frame — outgoing requests and
  incoming events/streams — useful when the wire misbehaves.
- Footer key hints are shown. Fuller theming and a backend-down banner are still
  light (an error line is written on reader EOF).

### Stage 5 — Confirmation / resume — ⛔ blocked on backend

Wire the flows the backend is still growing into (dev-plan Tasks 11–12).

- `signal.tool.call_requested` with `requires_confirmation: true` → a modal that
  replies with `request.tool.confirm`.
- Paused-run (`waiting_instruction`) resume.

Until the backend implements these, the UI treats all tool events as
informational (contract §6.6, §14).

This stage concerns paused **backend tool calls**. Frontend-local command
confirmation is already implemented by `InterfaceProtocol`: the TUI can render
`directive: "confirm"` as a modal and resolve its opaque continuation ID. That ID
must not be used as `request.tool.confirm` or a `tool_call_id`.

## 5. Structure

Keep it small. Grow the folders only when a stage needs them.

```text
src/aiix_tui/
  app.py        # Textual App + entry point (all of Stage 1 lives here)
  client.py     # subprocess + framed stdio (added in Stage 2)
  config.py     # load/save ~/.aiix/ settings (§6)
  commands.py   # slash-command registry (§7)
  widgets/      # transcript, activity, header, status (split out as stages need)
  styles.tcss   # default theme (Stage 4)
```

Rule: `aiix_tui` imports the shared framing helpers and nothing else from the
backend. A one-line CI check ("no `import aiix.` beyond the framing module inside
`aiix_tui`") keeps the boundary honest.

## 6. Configuration & Customization

The TUI is meant to be **fully customizable**. All customization lives in one
folder in the user's home directory, created on first run:

`~/.aiix/`  (Windows: `%USERPROFILE%\.aiix\`)

```text
~/.aiix/
  config.json       # settings (provider/model defaults, theme, behavior)
  keybindings.json  # optional key remaps
  themes/           # optional custom .tcss themes
  logs/             # optional saved protocol-frame logs from the inspector
```

(API-key / secret storage is deferred; see §8.)

`config.json` (all fields optional; shown with defaults):

```json
{
  "backend": {
    "python": "python",
    "args": ["-m", "aiix.main", "--mode", "stdio"]
  },
  "session": {
    "provider": "openai",
    "model": "gpt-4.1-mini",
    "instruction_names": null,
    "user_system_prompt": null,
    "max_iterations": null,
    "enable_session_memory": true
  },
  "ui": {
    "theme": "dark",
    "activity_panel": "summary",
    "show_inspector": false
  }
}
```

- The `session` block feeds straight into the protocol's `session_config`
  (contract §11) at session creation — so any safe backend setting is customizable
  from here without the TUI knowing backend internals.
- `backend` lets a user point at a different interpreter or launch args.
- Unknown keys are ignored, so the file stays forward-compatible.

Load precedence (later wins):

1. built-in defaults
2. `~/.aiix/config.json`
3. environment variables
4. command-line flags
5. runtime `/`-commands (e.g. `/model`, `/theme`)

`/configure` opens an editor for this file and writes it back; the folder is the
single source of truth for customization.

## 7. Slash Commands

The TUI sends composer text through the shared
`aiix_interface.InterfaceProtocol`. The protocol parses `/` commands, including
dotted paths, so the CLI and TUI use the same registry and handlers. TUI-only
commands may still be registered on that shared protocol instance.

Parsing rule:

- A composer line beginning with `/parent[.subcommand]` is a command; anything
  else is a chat message sent via `request.run.message`.
- To send a literal message that starts with `/`, type `//` (escapes to one `/`).

Built-in commands (starter set):

| Command | Effect |
| --- | --- |
| `/secret` | show the shared secret-management subcommands |
| `/secret.list` | list configured secret item names and status |
| `/secret.set <item> <value>` | set a secret; confirm before overwrite |
| `/secret.clear <item>` | confirm, then clear a secret |
| `/help` | list commands and current keybindings |
| `/configure` | edit `~/.aiix/config.json` (provider, model, theme, …) |
| `/model <name>` | change the model for later runs (updates `session_config`) |
| `/provider <name>` | change the provider |
| `/theme <name>` | switch theme live |
| `/new` | stop the current session and start a fresh one |
| `/clear` | clear the transcript view (UI only; backend history untouched) |
| `/inspect` | toggle the protocol inspector overlay (Stage 4) |
| `/status` | show run status, tokens, and estimated cost |
| `/quit` | graceful shutdown (stops the session, closes the backend) |

Design notes:

- Commands live in a small registry (name → handler + help text), so the set is
  **extensible** — new commands are added in one place, and this is the seam where
  user- or plugin-defined commands could plug in later.
- Commands that change `session_config` (`/model`, `/provider`) apply on the next
  session; the TUI re-sends config on the next `request.run.message` if the backend
  honors per-message overrides, or offers `/new` to apply cleanly.
- `/configure` and `/theme` read and write the `~/.aiix/` folder, keeping
  runtime changes and on-disk config in sync.

## 8. Secrets (API keys)

Secret handling respects the boundary: the TUI only collects a key and invokes
the shared language protocol. `GatewayClient` owns OS-vault access and forwards
the selected value into the backend's in-memory `SecretStore`; the TUI never reads
a key back in the clear.

Implemented in the current legacy TUI client:

- **Startup key load** — on launch the TUI sends `request.secret.status`; the backend
  adopts any key already available in its environment (e.g. `OPENAI_API_KEY`) and
  reports whether one is set. A key may also be supplied with the TUI's
  `--api_key` startup option.

Provided by the target `InterfaceProtocol` composition:

- **Named secret commands** — `/secret.list`, `/secret.set`, and `/secret.clear`
  operate only on names declared in config. Raw values are excluded from response
  and renderer contracts.
- **Confirmation UI** — overwrite/clear returns `directive: "confirm"` with a
  confirmation ID and safe prompt metadata. The TUI presents a modal and calls
  `resolve_confirmation(id, accepted)`. See the frontend obligations and reference
  flow in [interface-protocol.md](interface-protocol.md).
- **Persistence** — `GatewayClient` uses the OS credential vault when available,
  with a process-local in-memory fallback.

The former `/api` command is not supported.

## 9. Event → UI Mapping

The events each stage starts caring about. Everything not yet handled is dropped
safely (contract §13).

| Backend message | Handled from | UI effect |
| --- | --- | --- |
| `info.run.response` | Stage 1 | assistant chat bubble (`mode` `final` or `interrupted`) |
| `signal.error` | Stage 1 | error line on the turn |
| `signal.busy` | Stage 2 | soft "still working…" hint; keep the composer text |
| `signal.run.status` | Stage 2 | status line + spinner |
| `signal.agent.inference` | Stage 2 | thinking indicator |
| `signal.tool.*` | Stage 2 | activity item |
| `text/plain` stream frames | Stage 2 | stdout/stderr under the tool item |
| `signal.session.updated` | Stage 3 | header title + category + cost |
| `signal.subagent.*` | Stage 3 | nested activity group |
| backend `system` message | (never) | hidden from chat |

## 10. Testing

- Run the real backend with `AIIX_MODEL_BACKEND=mock` (already supported) so tests
  need no API key — same pattern as
  [scripts/test_cli_mock_stream.py](../scripts/test_cli_mock_stream.py).
- Drive the UI headless with `textual.pilot`; assert widget state.

## 11. Open Questions

- ~~Reuse the CLI's synchronous client or write a small async one?~~ Resolved: the
  shared **interface-protocol layer** (`aiix_interface`) is now the async core the
  CLI runs on; the TUI should migrate onto it (see §2 and
  [interface-protocol.md](interface-protocol.md)).
- Multi-session (a sidebar to list/switch conversations) is deliberately deferred.
  If it comes back later, it slots in as a new stage on top of this single-session
  base — the protocol already supports it.
- ~~Secret confirmation and persistence shape.~~ Resolved through the shared
  `/secret.*` commands, confirmation continuation contract, and OS credential
  vault (§8).

## 12. Summary

Start with a wrapper around `InterfaceProtocol` and `GatewayClient` (Stage 1).
Add live activity, then session info, then an inspector, then confirmation — one
layer per stage, each runnable. The TUI stays single-session throughout.
Customization lives in a `~/.aiix/` folder and is driven by shared `/` commands.
For this reference TUI, user input enters `InterfaceProtocol`; the actual
frontend/backend boundary remains the typed EventContract.
