# Task: Always-On Application Core Refactor

Turn the application core into a live **communication center** that hosts the agent
runtime and stays responsive at all times: it can receive user input at any moment
(even while a run is executing) and take the required action — dispatch a
conversation turn to the runtime, push runtime results back to the client, reply
**busy** when a run is already active, **interrupt** the runtime on request, and
service **independent** requests in parallel.

Status legend: ✅ done · 🚧 in progress · ⬜ not started

---

## Background (before this refactor)

The transport read loop ran each request to completion inline. A
`request.run.message` blocked the loop for the entire run, so the backend could
not read anything else until the run finished — no interrupt, no status check, no
second message. The spec described an `Interaction Service` and an `Event Bus` in
the application core, but that orchestration actually lived in the synchronous
`stdio_server`.

## Goal shape

- **Application core = communication center.** Hosts the runtime; mediates every
  message between clients and runtime.
- **Always listening.** Fast requests answered inline; runs offloaded to worker
  threads so the core never blocks.
- **Busy signal.** Second run on a busy session → `signal.busy` (not an error, not
  a queue).
- **Interrupt.** `request.run.stop` cancels the active run mid-flight
  (cooperative, never mid-write).
- **Parallel independent services.** Status/secret/other-session requests answered
  while a run is active.
- **Transport-agnostic.** Core takes parsed requests via `handle()`, emits via an
  injected `OutputChannel`; stdio is just one adapter.

---

## Phase 1 — Concurrent core (this change) ✅

- ✅ `CancellationToken` primitive — `src/aiix/runtime/cancellation.py`
- ✅ Runtime honors cooperative cancellation — `src/aiix/runtime/agent.py`
  - checks the token at loop top, after each model call, and before each tool call
  - finalizes a cancelled run as `interrupted` (not `failed`) and emits the status
- ✅ Cancellation threaded into subagents — `subagent.py`, `delegate_tool.py`,
  `tool_registry.py` (`ToolExecutionContext.cancellation`)
- ✅ `signal.busy` protocol builder — `src/aiix/domain/protocol.py`
- ✅ `ApplicationCore` + `OutputChannel` + `CoreRuntimeEventSink` —
  `src/aiix/application/core.py`
  - single-reader `handle()`; per-session run worker threads; busy detection;
    reader-thread interrupt; parallel independent services; serialized output;
    `shutdown()` cancels + joins workers
- ✅ Boundary reduced to a thin transport adapter — `src/aiix/boundary/stdio_server.py`
  - reads frames, calls `core.handle()`, writes via a lock-guarded `StdioOutputChannel`
- ✅ `event.run.response` gains `mode: "interrupted"` for stopped turns
- ✅ Docs updated — `docs/spec.md` (§6.2, §6.2.1, §9.4, §9.6, §13),
  `docs/ui-backend-contract.md` (§2.1, §7.2.1 `signal.busy`, §7.6, §9, §14),
  `docs/tui.md` (Stage 2, event map)
- ✅ Verification scripts
  - `scripts/smoke_stdio.py` — existing flow still green
  - `scripts/smoke_concurrency.py` — proves busy + parallel status + interrupt
  - `scripts/test_subagent_context.py`, `scripts/test_cli_mock_stream.py` — green

### Verify

```bash
python scripts/smoke_stdio.py
python scripts/smoke_concurrency.py
python scripts/test_subagent_context.py
python scripts/test_cli_mock_stream.py
python scripts/test_cli_interrupt.py   # busy + mid-run interrupt through the CLI
```

---

## Phase 2 — Client adoption

The CLI is the native interface; the TUI is a beautified CLI, so the CLI is wired
first and sets the behavior the TUI mirrors.

- ✅ CLI (`src/aiix/cli.py`) made always-on to match the core
  - dedicated reader thread drains backend frames off the input loop
  - blocking startup calls (status / session create / stop) reworked onto a
    request-correlation layer the reader fills
  - chat sends are non-blocking; streamed activity + reply presented as they arrive
  - `signal.busy` → soft "still running" hint; `interrupted` `event.run.response`
    → interrupted notice
  - `/stop` command and `Ctrl+C` (while a run is active) send `request.run.stop`
  - `drain()` on exit so piped "message then /exit" still captures the full turn
- ⬜ TUI: keep composer live during a run; render `signal.busy` as a soft hint
- ⬜ TUI: wire `[^c]` / `/stop` to `request.run.stop` and render the `interrupted`
  terminal (`event.run.status` + `interrupted` `event.run.response`)

## Phase 2b — Interface-protocol layer (shared frontend core) ✅

Extract the CLI/TUI-shared client concerns into one reusable layer so the CLI is a
plain-text frontend and the TUI (future) is a rendered frontend over the same core.

- ✅ New package `src/aiix_interface/`
  - `protocol.py` — `InterfaceProtocol` (backend launch/terminate, framed stdio,
    reader thread, request correlation, run/session state, actions:
    status/create/send/interrupt/stop/secret, `has_active_work`/`drain`)
  - `protocol.py` — `InterfaceObserver` / `NullObserver`: the layer delivers backend
    traffic; the frontend presents it (`on_request_sent` / `on_control_message` /
    `on_stream_chunk` / `on_backend_closed`)
  - `config.py` — `InterfaceConfig`: customizable backend command, session defaults,
    api key; loads defaults → `~/.aiix_cli/config.json` → env → overrides
- ✅ CLI rewired onto it — `src/aiix/cli.py` is now presentation-only: `CliRenderer`
  (the observer) + `run_cli` wiring; no transport/subprocess/correlation code left
- ✅ Docs — `docs/interface-protocol.md` (new), `docs/tui.md` (§2 + open question)
- ✅ `scripts/test_cli_interrupt.py` retargeted to drive `InterfaceProtocol` directly
- ⬜ Migrate the TUI off its private `aiix_tui/client.py` onto `InterfaceProtocol`
  (removes the duplicated transport client; gains always-on behavior for free)

## Phase 2c — Persistent OS-native secret storage ✅

Store the API key once in the OS credential vault and auto-load it on later runs,
so the user does not re-enter it every launch (backend still never persists it).

- ✅ New module `src/aiix_interface/secrets.py`
  - `SecretStore` protocol + `resolve_secret_store()`
  - `WindowsCredentialStore` (ctypes `advapi32` `CredRead/Write/Delete`), verified
    against the real Credential Manager on Windows
  - `MacOSKeychainStore` (via the `security` CLI)
  - `InMemorySecretStore` fallback (non-persistent; also used in tests)
- ✅ `InterfaceConfig` — `secret_name` / `credential_service` / `use_credential_store`
  (+ a `secrets` block in `~/.aiix_cli/config.json`)
- ✅ `InterfaceProtocol` — injectable `secret_store`; `create_session()` auto-loads a
  stored key into `session_config.api_key`; `set_secret(persist=True)` saves/clears
  it in the vault and reports `persisted` + `store`; `load_stored_api_key` /
  `has_stored_api_key` / `secret_store_label` helpers
- ✅ CLI — startup line reports whether a key was loaded or where to save one; `/api`
  says where the key was persisted
- ✅ `scripts/test_interface_secret.py` — auto-load + persist-on-set (injected store)
  and a real platform round-trip (self-cleaning)
- (dropped) Linux Secret Service backend — not needed for now; Linux falls back to
  the non-persistent in-memory store

## Phase 2d — Input parsing & structured responses ✅

`InterfaceProtocol` receives a line of text, classifies it, acts, and returns a
structured JSON result the CLI/TUI render.

- ✅ New module `src/aiix_interface/commands.py`
  - `InterfaceResponse` (sections: `status`, `message`, `data`, `directive`) with
    `to_dict()` / `to_json()`
  - `CommandRegistry` + built-in `/help`, `/stop`, `/status`, `/api`, `/exit`
    (+`/quit`), `/clear`; `/exit` and `/clear` carry a frontend `directive`
  - `run_terminal_command` — `!` commands via the shell, stdin detached, output
    captured into the result
- ✅ `InterfaceProtocol.handle_input(text)` — classifies by prefix:
  plain → conversation (core), `/` → internal command, `!` → terminal command,
  `//`/`!!` → escape to a literal message; plus `register_command` / `list_commands`
- ✅ CLI rewired — `run_cli` sends every line through `handle_input` and renders the
  result via `CliRenderer.render_response`, honoring `quit`/`clear` directives; no
  command parsing left in the CLI
- ✅ `scripts/test_interface_input.py` — conversation / internal / unknown / terminal
  (incl. non-zero exit) / directive / escape, and the JSON section contract
- ✅ CLI `--raw` flag — prints the structured JSON (each `handle_input` result plus
  backend events/stream frames) indented instead of rendered text, for a direct
  visual check; startup chrome suppressed so output stays pure JSON

## Phase 2e — `.aiix` workspace ✅

The interface layer owns a per-user `.aiix` workspace and points the backend at it.

- ✅ `InterfaceConfig` — `workspace` field (`~/.aiix`, or `$AIIX_HOME`), derived
  `config_path` / `sessions_dir` / `temp_dir`; `ensure_workspace()` creates
  `.aiix/{config.json, sessions/, temp/}` (config.json from a template, only if
  absent); config loads from `<workspace>/config.json`
- ✅ `build_backend_env()` sets `AIIX_WORKSPACE`, `AIIX_DATA_ROOT`
  (=`<workspace>/sessions`), `AIIX_TEMP_DIR` for the backend subprocess
- ✅ `InterfaceProtocol.start()` calls `ensure_workspace()` before launch
- ✅ Backend honors `AIIX_DATA_ROOT` — `stdio_server` no longer hardcodes `cwd/data`
  (passes through to `bootstrap`), so backend session data persists under
  `.aiix/sessions` and is restorable
- ✅ Tests isolate via `$AIIX_HOME` = temp dir (interface-based scripts); direct
  backend scripts keep using `AIIX_DATA_ROOT`
- ✅ Docs — `docs/interface-protocol.md` §6 (workspace), `docs/tui.md` folder rename
- ⬜ Backend consumption of `AIIX_TEMP_DIR` for tool scratch/artifacts (provisioned
  now; not yet used by any backend code)
- ✅ Bundled initial config — `src/aiix_interface/default_config.json` ships with the
  package (added to pyproject package-data); a fresh workspace copies it verbatim to
  `<workspace>/config.json`, and it is the source of first-run defaults before the
  copy is written
- ✅ `/reinit` command — `InterfaceProtocol.reinitialize_workspace()` recreates the
  workspace and resets config.json to the bundled initial (`ensure_workspace(force=True)`);
  session data is preserved. Covered by `scripts/test_interface_input.py`
- ✅ config.json holds no session info; a `cli` section carries interface behavior.
  First option `cli.develop_mode` (bool) → `InterfaceConfig.develop_mode`; when on,
  the CLI enables the protocol trace log by default (explicit `--log` still wins)
- ✅ Fixed trace-log/print race: `_on_control_message` enqueues each event *before*
  releasing a blocking waiter's `done`, so each handshake's trace is queued before
  the synchronous call returns

## Phase 2f — `InterfaceIO` (queue-based I/O conduit) ✅

Replace the push-observer with a single queue-based I/O object so the protocol
never prints or reads the terminal directly.

- ✅ New module `src/aiix_interface/io.py` — `InterfaceIO` (output queue + input
  queue) and `IOMessage(kind, payload)`; kinds `request`/`event`/`stream`/
  `response`/`system`/`closed`
- ✅ `InterfaceProtocol` emits ALL output to `io` (requests, backend events, tool
  streams, `handle_input` responses, closed) and reads input from `io`
  (`feed_input` + `process_next_input`); `handle_input` still returns the response
  for directive handling. Removed `InterfaceObserver` / `NullObserver`; added the
  `io` property. Chat state is cleared only *after* the terminal event is enqueued
  so a reply is queued before `has_active_work()` reports idle.
- ✅ CLI runs one **printer thread** draining `io` (single consumer → no multi-thread
  print race); `CliRenderer.render_item(IOMessage)` dispatches by kind; chrome is
  routed through the queue as `system` items to stay ordered with the trace
- ✅ `scripts/test_cli_interrupt.py` retargeted to drain the IO output queue
- ⬜ Terminal prompt (`>> `) still interleaves with printer output on a live console
  (inherent to `input()` blocking) — a later polish, not a race

## Phase 2g — Concurrent input intake ✅

Let the input queue drain while the user keeps adding input, by splitting the
producer (input reading) from the consumer (processing) onto separate threads.

- ✅ CLI: an **input thread** reads `input()` and only `put_input`s; the **main
  thread** is the consumer looping `process_next_input(timeout=0.2)` (draining the
  queue one line at a time, staying Ctrl+C-responsive via the poll). A slow command
  or long `!terminal` no longer blocks input intake — new lines queue and are
  processed after.
- ✅ `InterfaceIO.read_input(timeout)` now raises `queue.Empty` on timeout (vs None
  for real EOF) so the consumer can poll without confusing timeout with end-of-input
- ⬜ Still single-consumer: a slow command delays *subsequent queued* items (they
  wait their turn). Offloading commands/terminal to a worker pool (so they run
  concurrently) is the separate "execution module" idea, not done here.

## Phase 2h — prompt_toolkit line editor (prompt/output coherence) ✅

Fix async output clobbering the input line (e.g. `>> ` printing after a typed `/q`).

- ✅ Added `prompt_toolkit>=3.0` dependency (pyproject)
- ✅ CLI split: `_run_interactive` (real tty) uses a `PromptSession` under
  `patch_stdout()` — printer output prints *above* a persistent, redrawn `>> `
  prompt; `_run_batch` (piped / non-tty / `--raw`) uses a plain sequential
  `readline` loop. Both share `_serve` (read → `feed_input`/`process_next_input` →
  directive).
- ✅ `CliRenderer(simple=True)` for the interactive path: **plain text**, append-only
  logs, no Win32 console cursor/color (which fought prompt_toolkit and caused the
  in-place-rewrite races). Plain because `patch_stdout` prints writes literally and
  does not interpret embedded ANSI escapes — they'd show as `?[90m` junk. (Colored
  interactive output would need routing through prompt_toolkit's `ANSI`/formatted
  printing — a later polish.)
- ✅ `scripts/test_cli_prompt.py` drives the real `PromptSession` via prompt_toolkit's
  pipe-input harness (message + `/q`)
- Note: interactive processing is serial on the main thread (accepted: single
  execution module, one-by-one); a message streams above the prompt because its
  send is non-blocking, but a long `!terminal` pauses the prompt until it finishes.

## Phase 3 — Deeper interruption ⬜

- ⬜ Interrupt a run blocked **inside** a model call (today cancellation is noticed
  at the next checkpoint after the call returns) — pass cancellation into the model
  gateway / use a cancellable HTTP client
- ⬜ Interrupt a long-running shell tool mid-execution (terminate the subprocess on
  cancel) — `runtime/shell_tool.py`
- ⬜ Report a cancelled subagent as failed rather than an empty `completed` summary

## Phase 4 — Interaction / confirmation ⬜

- ⬜ Real `request.tool.confirm` routing through the core (`waiting_instruction`
  pause/resume), replacing the placeholder `await_tool_confirmation`
- ⬜ Persist the pending tool interaction so resume survives reconnects

## Phase 5 — Hardening ⬜

- ⬜ Guard concurrent storage mutations (e.g. `request.session.stop` racing a run
  worker's session writes) with per-session locking in the storage layer
- ⬜ Bounded worker pool / backpressure if many sessions run at once
- ⬜ Unit tests for the core dispatch table and cancellation edges (add a real test
  runner; today coverage is via `scripts/`)
- ⬜ CLI console polish: the reader thread now prints while the main thread sits in
  `input()`, so the `you>` prompt can interleave with streamed output (and Win32
  in-place log rewrites share the console across threads). Fine for the native
  CLI; the TUI is where this gets proper rendering.

---

## Notes / decisions

- **Threading, not asyncio.** The existing code is synchronous and the shell tool
  already uses threads; a thread-per-run model fits without rewriting the runtime.
  An asyncio transport can still sit in front of the same core later.
- **Cooperative cancellation** was chosen over forced thread kill so storage writes
  are never interrupted mid-flight and the run always ends at a clean checkpoint.
- **`signal.busy` is a first-reply signal**, joining `signal.accepted` /
  `signal.error`; the core returns exactly one of the three per `request.run.message`.
