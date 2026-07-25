# aiix — TODO

## Migrate the TUI onto the in-process orchestration layer

**Status:** open — deferred after the orchestration refactor (commit `40608cb`).

### Context

The orchestration refactor made the frontend and the orchestration layer run in
**one process** sharing an in-memory `EventBus`, and **dropped framed stdio**
from the run path (`aiix/boundary/stdio_server.py` was removed; `aiix/main.py` now
launches the CLI). See [docs/spec.md](docs/spec.md) §6.2 / §13 and
[docs/interface-protocol.md](docs/interface-protocol.md).

The TUI (`src/aiix_tui/`) was **not** migrated. It is a separate frontend that:

- launches the backend as a subprocess (`python -m aiix.main --mode stdio`), which
  no longer exists — `main.py` runs the CLI and no longer accepts `--mode stdio`;
- speaks framed stdio through its own `src/aiix_tui/client.py` (`BackendClient`),
  importing `aiix.boundary.stdio_transport`.

Its **imports still resolve** (the `stdio_transport` framing helpers were kept), but
it is **broken at runtime**: there is no stdio backend to connect to.

### What needs doing

Replace the TUI's private stdio client with the shared in-process seam, the same way
the CLI now works:

- Build an `EventBus` + `aiix.bootstrap.build_orchestrator(io=io)`, run the
  dispatch loop on a thread, and drive it through `aiix_interface.GatewayClient`
  (see [src/aiix_cli/app.py](src/aiix_cli/app.py) `run_cli` / `_serve` for the pattern).
- Drain the `EventBus` **output plane** from the Textual event loop and render
  each `BusItem` as widgets; feed user input by building contract requests via
  `GatewayClient` (`send_message`, `interrupt_run` on the emergency plane, etc.).
- Reuse the frontend-side helpers already in place: `GatewayClient.handle_input`
  classification, the `/command` registry (`aiix_interface/commands.py`), and the
  OS secret vault (`aiix_interface/secrets.py`).
- Remove `src/aiix_tui/client.py` (`BackendClient`) and the subprocess launch.
- Once nothing imports it, delete `src/aiix/boundary/stdio_transport.py` and the
  `aiix/boundary/` package (kept only for the TUI's imports today).

### Follow-ups

- Update [docs/tui.md](docs/tui.md) for the in-process model.
- Add a TUI smoke path (or extend `scripts/inproc_harness.py`) so the migration is
  covered like the CLI is.
