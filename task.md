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
