"""The native CLI frontend's session loop and entry point.

This module wires and hosts the in-process orchestration layer, runs the startup
handshake, and drives the read/render loop. Presentation is delegated to
`aiix_cli.renderer.CliRenderer`; transport, correlation, and run state live in
`aiix_interface.InterfaceProtocol`; typed backend actions, correlation, and run
state live in `GatewayClient`. This module holds only the frontend's own loop.
"""

from __future__ import annotations

import argparse
import sys
import threading
from pathlib import Path
from collections import deque

from aiix.bootstrap import build_orchestrator
from aiix.orchestration.ports import PortPackage
from aiix_interface import (
    EventBus,
    GatewayClient,
    InterfaceConfig,
    InterfaceInbox,
    InterfaceProtocol,
    InterfaceResponse,
    UserInteraction,
    confirmation_interaction,
)

from aiix_cli.renderer import CliRenderer


def _render_output_item(
    protocol: InterfaceProtocol,
    renderer: CliRenderer,
    item,
) -> None:
    """Track, filter, and render one item from the frontend's inbox.

    The client is told about each contract event *before* rendering so
    `has_active_work()` clears exactly when the user sees a turn's terminal event.
    """

    if isinstance(item, PortPackage):
        protocol.client.note_output(item)
    filtered = protocol.filter_output_item(item)
    if filtered is not None:
        renderer.render_item(filtered)


def _printer_loop(
    protocol: InterfaceProtocol,
    inbox: InterfaceInbox,
    renderer: CliRenderer,
    stop_event: threading.Event,
    interactions: deque[UserInteraction],
    interactions_lock: threading.Lock,
) -> None:
    """Drain this frontend's inbox and render each item on one dedicated thread.

    A single consumer is what removes the multi-thread print races: the
    orchestrator's threads and the input path both only *enqueue*; this loop is the
    only printer.
    """

    while not stop_event.is_set():
        item = inbox.poll(timeout=0.15)
        if item is not None:
            _capture_tool_interaction(item, interactions, interactions_lock)
            _render_output_item(protocol, renderer, item)
    for item in inbox.drain():
        _capture_tool_interaction(item, interactions, interactions_lock)
        _render_output_item(protocol, renderer, item)


def _capture_tool_interaction(
    item: object,
    interactions: deque[UserInteraction],
    interactions_lock: threading.Lock,
) -> None:
    """Queue one asynchronous backend interaction for numeric CLI input."""

    if not isinstance(item, PortPackage):
        return
    from aiix.orchestration.ports import InterfaceEndpoint

    if item.data_type is not InterfaceEndpoint.PortDataType.TOOL_CALL_REQUESTED:
        return
    payload = item.payload
    if not bool(getattr(payload, "requires_confirmation", False)):
        return
    signature = str(getattr(payload, "signature", "")).strip()
    tool_name = str(getattr(payload, "tool_name", "tool"))
    candidates = tuple(getattr(payload, "confirmation_options", ())) or (
        "approve",
        "reject",
    )
    prompt = (
        "Approve the shell command?"
        if tool_name == "shell_command"
        else f"Approve {tool_name}?"
    )
    interaction = confirmation_interaction(
        signature,
        prompt,
        include_other=True,
        candidates=candidates,
    )
    with interactions_lock:
        interactions.append(interaction)


def run_cli(
    log_mode: str | None,
    api_key: str | None,
    raw: bool = False,
    memory_path: Path | None = None,
) -> int:
    """Run the CLI over the in-process orchestration layer.

    The frontend and the orchestrator run in one process and share an in-memory
    `EventBus`. An interactive terminal uses prompt_toolkit so async output can
    print above a persistent input line without clobbering it. A non-interactive
    (piped) stdin, or `--raw`, uses a plain sequential loop.
    """

    config = InterfaceConfig.load(api_key=api_key)
    # `develop_mode` in the config's `cli` section turns on the protocol trace log
    # by default; an explicit `--log` flag still wins.
    effective_log_mode = log_mode
    if effective_log_mode is None and config.develop_mode:
        effective_log_mode = "format"

    # Prepare the workspace before starting the backend: create `~/.aiix` and write
    # a full `config.json` (backend `core` default + the frontend's `cli`/`secrets`).
    # The orchestrator then just loads it on `request.workspace.init`.
    config.ensure_workspace()
    bus = EventBus()
    orchestrator, _ = build_orchestrator(bus=bus, memory_path=memory_path)
    client = GatewayClient(config, bus, core_tool_service=orchestrator)
    protocol = InterfaceProtocol(client, memory_path=memory_path)

    interactive = (not raw) and sys.stdin.isatty() and sys.stdout.isatty()
    if interactive:
        return _run_interactive(client, protocol, bus, orchestrator, effective_log_mode)
    return _run_batch(client, protocol, bus, orchestrator, effective_log_mode, raw)


def _ask_job_recovery(
    client: GatewayClient,
    protocol: InterfaceProtocol,
    read_line,
    *,
    interactive: bool,
) -> bool:
    """Ask about unfinished jobs from an earlier run; return whether input ended.

    Piped input is the user's script, so it is never consumed by a startup question;
    that run is told to answer with /jobs.recover instead.
    """

    if client.pending_job_recovery <= 0:
        return False
    if not interactive:
        client.inbox.note_system(
            f"sys> {client.pending_job_recovery} background shell job(s) from an "
            "earlier AIIX run did not finish. Use /jobs.recover to recover or "
            "discard them."
        )
        return False
    response = protocol.job_recovery_prompt()
    if response is None:
        return False
    _response, end_of_input = _resolve_cli_interaction(protocol, response, read_line)
    return end_of_input


def _run_interactive(
    client: GatewayClient,
    protocol: InterfaceProtocol,
    bus: EventBus,
    orchestrator,
    log_mode: str | None,
) -> int:
    """Drive the CLI with a prompt_toolkit line editor for a real terminal.

    `patch_stdout()` makes the printer thread's writes appear *above* a persistent
    `>> ` prompt and redraws the prompt (with whatever the user has typed) below —
    so streamed output never clobbers the input line.
    """

    from prompt_toolkit import PromptSession
    from prompt_toolkit.patch_stdout import patch_stdout
    from prompt_toolkit.shortcuts import clear as _pt_clear

    key_bindings = _build_cli_key_bindings(client)
    session: PromptSession = PromptSession(key_bindings=key_bindings)
    with patch_stdout():
        # Created inside patch_stdout so it writes through the patched stdout.
        renderer = CliRenderer(log_mode=log_mode, simple=True)

        def read_line(prompt: str = ">> ") -> str:
            return session.prompt(prompt)

        return _serve(
            client,
            protocol,
            bus,
            orchestrator,
            renderer,
            read_line,
            clear_screen=_pt_clear,
            interactive=True,
        )


def _build_cli_key_bindings(client: GatewayClient):
    """Build interactive bindings for clipboard paste and run interruption."""

    from prompt_toolkit.key_binding import KeyBindings

    from aiix_cli.clipboard import read_clipboard_text

    key_bindings = KeyBindings()

    @key_bindings.add("c-v")
    def _paste_from_clipboard(event) -> None:
        """Insert the OS clipboard's text at the cursor."""

        text = read_clipboard_text()
        if text:
            event.current_buffer.insert_text(text)

    @key_bindings.add("escape", eager=True)
    def _interrupt_on_escape(event) -> None:
        """Interrupt active work without submitting or changing the input line."""

        _ = event
        if client.has_active_work():
            client.interrupt_run()

    return key_bindings


def _run_batch(
    client: GatewayClient,
    protocol: InterfaceProtocol,
    bus: EventBus,
    orchestrator,
    log_mode: str | None,
    raw: bool,
) -> int:
    """Drive the CLI sequentially for piped input or `--raw` (no line editor)."""

    renderer = CliRenderer(log_mode=log_mode, raw=raw)

    def read_line(prompt: str = ">> ") -> str:
        _ = prompt
        line = sys.stdin.readline()
        if line == "":
            raise EOFError
        return line.rstrip("\n")

    return _serve(
        client,
        protocol,
        bus,
        orchestrator,
        renderer,
        read_line,
        clear_screen=None,
        interactive=False,
    )


def _serve(
    client: GatewayClient,
    protocol: InterfaceProtocol,
    bus: EventBus,
    orchestrator,
    renderer: CliRenderer,
    read_line,
    clear_screen,
    *,
    interactive: bool = False,
) -> int:
    """Run the session loop: start the orchestrator, handshake, then read + process.

    The orchestrator dispatch loop runs on its own thread reading the shared bus.
    The startup handshake (attach, status, create session) drains the frontend's
    inbox directly, so it happens **before** the printer thread starts; the printer
    then becomes the single consumer for the interactive phase. `read_line` raises
    EOFError at end / Ctrl+D and KeyboardInterrupt on Ctrl+C.
    """

    loop_thread = threading.Thread(
        target=orchestrator.run_forever,
        name="aiix-orchestrator",
        daemon=True,
    )
    loop_thread.start()

    stop_event = threading.Event()
    interactions: deque[UserInteraction] = deque()
    interactions_lock = threading.Lock()
    printer: threading.Thread | None = None
    try:
        # Hand over an inbox before anything else: replies arrive on this frontend's
        # own port, including the reply to the workspace request below.
        client.attach()
        # Then establish the workspace: the orchestrator has no services until it
        # succeeds, and stops outright if it fails.
        client.init_workspace()
        client.create_session()
        if not renderer._raw:
            _report_api_key_warning(client)
        # Before the printer starts, so the question owns the terminal.
        if _ask_job_recovery(client, protocol, read_line, interactive=interactive):
            return 0
        renderer.set_interactive(True)
        history_provider = getattr(renderer, "conversation_history", None)
        if callable(history_provider):
            protocol.set_history_provider(history_provider)

        # Start the single output consumer only after the blocking handshake, so
        # the two never both drain the inbox.
        printer = threading.Thread(
            target=_printer_loop,
            args=(
                protocol,
                client.inbox,
                renderer,
                stop_event,
                interactions,
                interactions_lock,
            ),
            name="aiixc-printer",
            daemon=True,
        )
        printer.start()

        while True:
            try:
                line = read_line(">> ")
            except EOFError:
                break
            except KeyboardInterrupt:
                # Ctrl+C interrupts an active run instead of quitting; press it
                # again (or use /q) when nothing is running to leave.
                if client.has_active_work():
                    client.interrupt_run()
                    continue
                break

            if not line.strip():
                continue

            record_user_input = getattr(renderer, "record_user_input", None)
            handled, end_of_input = _resolve_queued_tool_interaction(
                line,
                protocol,
                read_line,
                interactions,
                interactions_lock,
                record_user_input=(
                    record_user_input if callable(record_user_input) else None
                ),
            )
            if end_of_input:
                break
            if handled:
                continue

            # Classify + act; the result is queued on the inbox (rendered by the
            # printer). Only the directive is handled here.
            if callable(record_user_input):
                record_user_input(line)
            response = protocol.handle_input(line)
            if response.directive == "interact":
                response, end_of_input = _resolve_cli_interaction(
                    protocol,
                    response,
                    read_line,
                )
                if end_of_input:
                    break
            if response.directive == "quit":
                break
            if response.directive == "clear" and clear_screen is not None:
                clear_screen()

        # Let any run started right before exit finish streaming its reply so a
        # piped "message then /q" still captures the full turn.
        client.drain()
        return 0
    finally:
        stop_event.set()
        if printer is not None:
            printer.join(timeout=2)
        # Stop the orchestrator loop, then flush whatever it emitted on the way out.
        bus.close_input()
        loop_thread.join(timeout=5)
        for item in client.inbox.drain():
            _render_output_item(protocol, renderer, item)


def _resolve_cli_interaction(
    protocol: InterfaceProtocol,
    response: InterfaceResponse,
    read_line,
) -> tuple[InterfaceResponse, bool]:
    """Render numbered choices for a protocol continuation and resolve it.

    The protocol contract carries only safe display metadata. Any sensitive value
    remains inside the protocol's pending callback and is never returned to the
    CLI.
    """

    try:
        interaction = UserInteraction.from_dict(response.data.get("interaction"))
    except ValueError:
        return protocol.resolve_confirmation("", False), False
    presentation = "\n".join((interaction.prompt, *interaction.numbered_lines()))
    while True:
        try:
            answer = read_line(f"{presentation}\nSelect an option: ")
        except EOFError:
            # No answer is not a deny: nothing a deny would do runs.
            return (
                protocol.resolve_confirmation(
                    interaction.interaction_id, False, answered=False
                ),
                True,
            )
        except KeyboardInterrupt:
            return (
                protocol.resolve_confirmation(
                    interaction.interaction_id, False, answered=False
                ),
                False,
            )
        option = interaction.option_for_number(answer) or interaction.option_for_value(answer)
        if option is not None:
            break
    accepted = option is not None and option.value == "approve"
    return protocol.resolve_confirmation(interaction.interaction_id, accepted), False


def _resolve_queued_tool_interaction(
    line: str,
    protocol: InterfaceProtocol,
    read_line,
    interactions: deque[UserInteraction],
    interactions_lock: threading.Lock,
    record_user_input=None,
) -> tuple[bool, bool]:
    """Treat a number as the answer to the oldest asynchronous tool request."""

    with interactions_lock:
        interaction = interactions[0] if interactions else None
    if interaction is None:
        return False, False
    option = interaction.option_for_number(line)
    if option is None:
        return line.strip().isdecimal(), False

    direction: str | None = None
    end_of_input = False
    if option.requires_direction:
        while not direction and not end_of_input:
            try:
                direction = read_line(f"{interaction.direction_prompt}\n>> ").strip()
            except EOFError:
                end_of_input = True
            except KeyboardInterrupt:
                direction = None
                break
        if direction and callable(record_user_input):
            record_user_input(direction)
    decision = "approve" if option.value == "approve" else "reject"
    protocol.confirm_tool(interaction.interaction_id, decision, direction or None)
    with interactions_lock:
        if interactions and interactions[0] == interaction:
            interactions.popleft()
    return True, end_of_input


def _report_api_key_warning(client: GatewayClient) -> None:
    """Report only an actionable missing-key warning; success stays quiet."""

    status = client.refresh_secret_status()
    if status.get("is_set"):
        return

    store = client.secret_store_label
    if client.secret_store_is_persistent:
        client.inbox.note_system(
            "sys> no api key set. Use "
            f"/secret.set {client.config.credential_name} <value> to save one to {store}."
        )
    else:
        client.inbox.note_system(
            "sys> no api key set. Use "
            f"/secret.set {client.config.credential_name} <value> "
            "for this session (not persisted here)."
        )


def build_parser() -> argparse.ArgumentParser:
    """Build the CLI argument parser."""

    parser = argparse.ArgumentParser(description="Interactive aiix CLI client")
    parser.add_argument(
        "--log",
        nargs="?",
        const="format",
        choices=("raw", "format"),
        help="Print protocol messages in orange. Use 'raw' or 'format'; 'format' is the default when the flag is present.",
    )
    parser.add_argument(
        "--api_key",
        help="Override the selected model's API key for this session.",
    )
    parser.add_argument(
        "--raw",
        action="store_true",
        help="Print the protocol's structured JSON (handle_input results and backend "
        "events) as indented JSON instead of rendered text, as a direct visual check.",
    )
    parser.add_argument(
        "--load_memory",
        type=Path,
        metavar="PATH",
        help="Use this memory file (or the memory.json in this folder) instead of "
        "the workspace's own memory. It is created on first write.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """Parse arguments and run the interactive CLI."""

    parser = build_parser()
    args = parser.parse_args(argv)
    return run_cli(
        log_mode=args.log,
        api_key=args.api_key,
        raw=args.raw,
        memory_path=args.load_memory,
    )


if __name__ == "__main__":
    raise SystemExit(main())
