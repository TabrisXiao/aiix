# aiix TUI Design (Draft)

## 1. Purpose

A Terminal User Interface (TUI) frontend for `aiix`.

`aiix` today is backend-first with a thin test CLI ([src/aiix/cli.py](../src/aiix/cli.py)).
The TUI gives it a real terminal chat experience while keeping a clean split:
**the TUI is the frontend, `aiix` is the backend, and they only meet at the
`stdio` protocol.**

This design starts from the smallest thing that works and adds one layer at a
time. Each stage is usable on its own.

Scope: **one session at a time.** Multi-session (a sidebar to list and switch
between conversations) is out of scope for now. The TUI opens exactly one backend
session and lives in it.

Status: `draft`. **Stages 1–4 are implemented** in `src/aiix_tui/`; Stage 5 is
blocked on the backend (see below).

Run it:

```powershell
python -m pip install -e ".[tui]"
aiix-tui                       # needs an OpenAI key: --api_key=... or OPENAI_API_KEY
$env:AIIX_MODEL_BACKEND="mock"; aiix-tui   # no key needed, echoes a mock reply
```

## 2. The One Rule

The TUI is a **pure protocol client**.

- It launches the backend as a subprocess: `python -m aiix.main --mode stdio`.
- It talks only through framed `stdin`/`stdout`
  (see [docs/ui-backend-contract.md](ui-backend-contract.md)).
- It **never** imports `aiix.runtime`, `aiix.application`, `aiix.storage`, etc.
- The backend stays the authority for sessions, runs, models, tools, and secrets.

> **Shared core.** The transport/correlation/lifecycle/config half of "being a
> protocol client" now lives in the reusable **interface-protocol layer**
> (`aiix_interface`, see [interface-protocol.md](interface-protocol.md)), which the
> native CLI already sits on. The TUI stays a rendered frontend; its remaining work
> is to swap its private `client.py` for `InterfaceProtocol` + a widget-driving
> observer, inheriting the always-on behavior (busy, mid-run stop) for free. Until
> that migration lands (tracked in [../task.md](../task.md)), the stages below
> describe the TUI's own synchronous client.

```mermaid
flowchart LR
    TUI["TUI (frontend)"] <-->|framed stdio| BE["aiix (backend)<br/>python -m aiix.main --mode stdio"]
```

The only thing the two sides share is the wire format. The CLI already implements
it in [stdio_transport.py](../src/aiix/boundary/stdio_transport.py); the TUI reuses
those same framing helpers and adds nothing to the backend.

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
A minimal config load exists from Stage 1; the full `~/.aiix_cli/` folder,
`/configure`, and the rest of the slash-command set fill in through Stages 1–3.
Secret handling (the API key) is deferred — see §8.

### Stage 1 — Chat (the whole thing in one file) — ✅ implemented

The minimum viable TUI: one session, send a message, see the reply.

- Launch the backend subprocess, `status_check`, `session.create`.
- For now, pass the API key through the existing `--api_key` flag / env var like
  the CLI does; proper secret handling is deferred (§8).
- Screen = transcript (scrollable) + input box.
- Send `request.run.message`; show the assistant text from `event.run.response`.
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
  phases (`thinking...`) from `event.run.status` / `event.agent.inference`.
- Add an **activity panel** for tool events (`event.tool.*`), subagent brackets,
  and their streamed stdout/stderr (`text/plain` frames).
- **Stop-run now available:** the backend loop is concurrent (spec §6.2.1), so
  `request.run.stop` is serviced mid-run. `[^c]` can send it while a run streams;
  the run ends with `event.run.status` = `interrupted` and an `interrupted`
  `event.run.response`. Sending a new message while a run is active gets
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
  `event.session.updated` to replace the provisional title when triage renames it.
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

- `event.tool.call_requested` with `requires_confirmation: true` → a modal that
  replies with `request.tool.confirm`.
- Paused-run (`waiting_instruction`) resume.

Until the backend implements these, the UI treats all tool events as
informational (contract §6.6, §14).

## 5. Structure

Keep it small. Grow the folders only when a stage needs them.

```text
src/aiix_tui/
  app.py        # Textual App + entry point (all of Stage 1 lives here)
  client.py     # subprocess + framed stdio (added in Stage 2)
  config.py     # load/save ~/.aiix_cli/ settings (§6)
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

`~/.aiix_cli/`  (Windows: `%USERPROFILE%\.aiix_cli\`)

```text
~/.aiix_cli/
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
2. `~/.aiix_cli/config.json`
3. environment variables
4. command-line flags
5. runtime `/`-commands (e.g. `/model`, `/theme`)

`/configure` opens an editor for this file and writes it back; the folder is the
single source of truth for customization.

## 7. Slash Commands

The TUI provides built-in commands invoked with a leading `/`. They are a
**frontend feature** — parsed and handled by the TUI, never sent to the backend as
chat. A command may *cause* protocol requests (e.g. `/new` creates a session), but
the command layer itself is pure UI.

Parsing rule:

- A composer line beginning with `/` is a command; anything else is a chat message
  sent via `request.run.message`.
- To send a literal message that starts with `/`, type `//` (escapes to one `/`).

Built-in commands (starter set):

| Command | Effect |
| --- | --- |
| `/api <key>` | store the model API key in the backend secret store (§8) — ✅ implemented |
| `/help` | list commands and current keybindings |
| `/configure` | edit `~/.aiix_cli/config.json` (provider, model, theme, …) |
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
- `/configure` and `/theme` read and write the `~/.aiix_cli/` folder, keeping
  runtime changes and on-disk config in sync.

## 8. Secrets (API keys)

Secret handling respects the boundary: the backend owns an in-memory `SecretStore`
(spec §7.8, §11.1); the TUI only **collects and forwards** a key over the protocol,
never imports the secret module, and never reads a key back in the clear.

Implemented now (via a small secret protocol, contract §6.7–6.8, §7.3.1):

- **`/api <key>`** sends `request.secret.set { value }`; the backend stores it under
  `secret_name` (default `openai_api_key`) and replies with `event.secret.status`
  (`is_set` + masked tail only). The raw key is never echoed into the transcript.
- **Startup key load** — on launch the TUI sends `request.secret.status`; the backend
  adopts any key already available in its environment (e.g. `OPENAI_API_KEY`) and
  reports whether one is set. So a user who already exported a key starts ready; one
  who hasn't sees a prompt to run `/api`.

Still deferred (a later pass):

- On-disk persistence — no key is written to disk today; it lives only in the backend
  process memory for the session. An opt-in `~/.aiix_cli/secrets.json` or an OS
  keyring is the likely future shape, behind the same `/api` command.
- Clearing/rotating UX beyond `/api` with an empty value (which clears the key).

## 9. Event → UI Mapping

The events each stage starts caring about. Everything not yet handled is dropped
safely (contract §13).

| Backend message | Handled from | UI effect |
| --- | --- | --- |
| `event.run.response` | Stage 1 | assistant chat bubble (`mode` `final` or `interrupted`) |
| `signal.error` | Stage 1 | error line on the turn |
| `signal.busy` | Stage 2 | soft "still working…" hint; keep the composer text |
| `event.run.status` | Stage 2 | status line + spinner |
| `event.agent.inference` | Stage 2 | thinking indicator |
| `event.tool.*` | Stage 2 | activity item |
| `text/plain` stream frames | Stage 2 | stdout/stderr under the tool item |
| `event.session.updated` | Stage 3 | header title + category + cost |
| `event.subagent.*` | Stage 3 | nested activity group |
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
- Secret handling is deferred (§8) — the shape of the `/secret` flow and whether to
  persist keys on disk are left for that later pass.

## 12. Summary

Start with a one-file chat client over `stdio` (Stage 1). Add live activity, then
session info, then an inspector, then confirmation — one layer per stage, each
runnable. The TUI stays single-session throughout. Customization lives in a
`~/.aiix_cli/` folder and is driven by `/`-commands like `/configure`; secret
handling is deferred to a later pass (§8). The TUI never imports backend internals;
the only shared surface is the wire format. That gives `aiix` a clean
frontend/backend split without a heavy frontend.
