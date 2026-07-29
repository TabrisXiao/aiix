# aiix — TODO

No open repository-level tasks are currently recorded here.

## Completed: migrate the TUI onto the in-process orchestration layer

The TUI now composes the same `EventBus`, `GatewayClient`, and
`InterfaceProtocol` stack as the CLI. It supports the shared dotted command
system, local terminal commands, model selection, run interruption, and
frontend-local confirmation continuations.

The obsolete `aiix_tui.client` subprocess client and unused
`aiix.boundary.stdio_transport` framing helpers were removed. The implementation
is covered by `scripts/test_tui_interface.py` and documented in `docs/tui.md`.
