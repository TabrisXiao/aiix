"""Frontend-neutral language protocol for aiix interfaces.

`InterfaceProtocol` owns the user-facing language understood by every frontend:

- plain text becomes a typed backend run request through `GatewayClient`
- `/commands` are resolved through the shared command registry
- `!commands` execute in the local shell
- `//` and `!!` escape the command prefixes

The protocol contains no presentation code. CLI and TUI frontends feed it text,
render the returned/emitted `InterfaceResponse`, and honor optional directives
such as `quit`, `clear`, or `confirm`.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any

from aiix.domain.protocol import new_message_id
from aiix.orchestration.event_contract import Event, EventType
from aiix_interface.commands import (
    CommandContext,
    CommandHandler,
    CommandRegistry,
    InterfaceResponse,
    InternalCommand,
    build_default_registry,
    command_response,
    conversation_response,
    error_response,
    run_terminal_command,
)
from aiix_interface.config import InterfaceConfig
from aiix_interface.gateway_client import GatewayClient, InterfaceError


class InputKind(str, Enum):
    """Kinds of language input recognized by the interface protocol."""

    EMPTY = "empty"
    CONVERSATION = "conversation"
    INTERNAL_COMMAND = "internal_command"
    TERMINAL_COMMAND = "terminal_command"


@dataclass(frozen=True, slots=True)
class ParsedInput:
    """One parsed line, independent of any frontend or backend transport."""

    raw_input: str
    kind: InputKind
    content: str = ""
    command_name: str = ""
    command_path: tuple[str, ...] = ()
    argument: str = ""
    escaped: bool = False


class InterfaceInputParser:
    """Parse frontend text into the language protocol's stable input kinds."""

    def parse(self, text: str) -> ParsedInput:
        """Classify one line and extract its command or conversation content."""

        stripped = text.strip()
        if not stripped:
            return ParsedInput(raw_input=text, kind=InputKind.EMPTY)

        if stripped.startswith("//") or stripped.startswith("!!"):
            return ParsedInput(
                raw_input=text,
                kind=InputKind.CONVERSATION,
                content=stripped[1:],
                escaped=True,
            )
        if stripped.startswith("/"):
            body = stripped[1:]
            parts = body.split(maxsplit=1)
            command_name = parts[0].lower() if parts else ""
            return ParsedInput(
                raw_input=text,
                kind=InputKind.INTERNAL_COMMAND,
                command_name=command_name,
                command_path=tuple(command_name.split(".")) if command_name else (),
                argument=parts[1] if len(parts) > 1 else "",
            )
        if stripped.startswith("!"):
            return ParsedInput(
                raw_input=text,
                kind=InputKind.TERMINAL_COMMAND,
                content=stripped[1:].strip(),
            )
        return ParsedInput(
            raw_input=text,
            kind=InputKind.CONVERSATION,
            content=stripped,
        )


TerminalRunner = Callable[..., InterfaceResponse]
ConfirmationHandler = Callable[[], InterfaceResponse]


@dataclass(slots=True)
class _PendingConfirmation:
    """Keep a deferred command operation in memory until a frontend answers."""

    action: str
    raw_input: str
    on_confirm: ConfirmationHandler


class InterfaceProtocol:
    """Parse and execute the shared language used by CLI and TUI frontends."""

    def __init__(
        self,
        client: GatewayClient,
        *,
        parser: InterfaceInputParser | None = None,
        commands: CommandRegistry | None = None,
        terminal_runner: TerminalRunner = run_terminal_command,
    ) -> None:
        """Compose parsing, commands, local execution, and backend dispatch."""

        self._client = client
        self._parser = parser or InterfaceInputParser()
        self._commands = commands or build_default_registry()
        self._terminal_runner = terminal_runner
        self._awaiting_model_selection = False
        self._pending_confirmations: dict[str, _PendingConfirmation] = {}

    @property
    def client(self) -> GatewayClient:
        """Return the typed backend client used to emit event-contract requests."""

        return self._client

    @property
    def config(self) -> InterfaceConfig:
        """Return the shared interface configuration."""

        return self._client.config

    @property
    def session_id(self) -> str | None:
        """Return the active backend session id."""

        return self._client.session_id

    @property
    def current_model(self) -> str:
        """Return the model selected for this frontend session."""

        return self._client.current_model

    @property
    def awaiting_model_selection(self) -> bool:
        """Return whether the next unescaped conversation input selects a model."""

        return self._awaiting_model_selection

    @property
    def secret_store_label(self) -> str:
        """Return the active credential store's display label."""

        return self._client.secret_store_label

    def parse_input(self, text: str) -> ParsedInput:
        """Expose parsing for frontends that want to inspect input before execution."""

        return self._parser.parse(text)

    def handle_input(self, text: str) -> InterfaceResponse:
        """Parse, execute, emit, and return one structured frontend response."""

        parsed = self.parse_input(text)
        response = self._dispatch(parsed)
        self._emit_response(response)
        return response

    def filter_output_item(self, item: Any) -> Any | None:
        """Apply shared presentation policy to one output-plane item.

        Tool lifecycle events remain visible so frontends can report running,
        finished, and failed calls. Only the high-volume stdout/stderr stream
        chunks are omitted when ``cli.setup.suppress_tool_output`` is enabled.
        Frontend-local terminal commands are unaffected because their captured
        output is an ``InterfaceResponse``, not a backend tool stream.
        """

        if (
            self.config.suppress_tool_output
            and isinstance(item, Event)
            and item.type is EventType.STREAM_CHUNK
        ):
            return None
        return item

    def register_command(self, name: str, handler: CommandHandler, summary: str = "") -> None:
        """Register or replace a command for every frontend using this instance."""

        self._commands.register(name, handler, summary)

    def list_commands(self) -> list[InternalCommand]:
        """Return the shared command set in stable name order."""

        return self._commands.all()

    def list_subcommands(self, parent: str) -> list[InternalCommand]:
        """Return direct children of a dotted parent command."""

        return self._commands.children(parent)

    def available_models(self) -> list[str]:
        """Return configured model names in display order."""

        return self._client.available_models()

    def begin_model_selection(self) -> None:
        """Treat the next conversation-shaped input as a model selector."""

        self._awaiting_model_selection = True

    def select_model(self, selector: str) -> dict[str, Any]:
        """Select a configured backend model and leave selection mode."""

        selected = self._client.select_model(selector)
        self._awaiting_model_selection = False
        return selected

    def has_active_work(self) -> bool:
        """Return whether the backend client has an active chat turn."""

        return self._client.has_active_work()

    def interrupt_run(self) -> None:
        """Forward an interrupt through the typed backend event contract."""

        self._client.interrupt_run()

    def has_stored_api_key(self) -> bool:
        """Return whether the selected model has a persisted credential."""

        return self._client.has_stored_api_key()

    def available_secret_names(self) -> list[str]:
        """Return secret item names declared by interface configuration."""

        return self._client.available_secret_names()

    def has_secret(self, secret_name: str) -> bool:
        """Return whether one configured secret currently has a value."""

        return self._client.has_secret(secret_name)

    def set_named_secret(self, secret_name: str, value: str) -> dict[str, Any]:
        """Set or clear one explicitly named secret."""

        return self._client.set_secret(value, secret_name=secret_name)

    def set_secret(self, value: str) -> dict[str, Any]:
        """Set or clear the selected model's credential."""

        return self._client.set_secret(value)

    def request_confirmation(
        self,
        *,
        raw_input: str,
        prompt: str,
        action: str,
        on_confirm: ConfirmationHandler,
        details: dict[str, Any] | None = None,
    ) -> InterfaceResponse:
        """Return a frontend confirmation contract and retain its action in memory.

        Sensitive command arguments must not be placed in `raw_input`, `prompt`, or
        `details`; the callback closure is the only place a deferred secret value
        is retained.
        """

        confirmation_id = new_message_id("confirm")
        self._pending_confirmations[confirmation_id] = _PendingConfirmation(
            action=action,
            raw_input=raw_input,
            on_confirm=on_confirm,
        )
        confirmation = dict(details or {})
        confirmation.update(
            {
                "id": confirmation_id,
                "action": action,
                "prompt": prompt,
                "default": "no",
            }
        )
        return command_response(
            raw_input,
            prompt,
            code="CONFIRMATION_REQUIRED",
            data={"confirmation": confirmation},
            directive="confirm",
        )

    def resolve_confirmation(
        self,
        confirmation_id: str,
        accepted: bool,
    ) -> InterfaceResponse:
        """Resolve a pending command continuation and emit its final response."""

        pending = self._pending_confirmations.pop(confirmation_id, None)
        if pending is None:
            response = error_response(
                "",
                "The confirmation request is no longer available.",
                code="UNKNOWN_CONFIRMATION",
                kind="internal_command",
            )
        elif not accepted:
            response = command_response(
                pending.raw_input,
                f"Cancelled: {pending.action}.",
                code="CANCELLED",
                data={"action": pending.action, "confirmed": False},
            )
        else:
            try:
                response = pending.on_confirm()
            except InterfaceError as exc:
                response = error_response(
                    pending.raw_input,
                    str(exc),
                    code="COMMAND_FAILED",
                    kind="internal_command",
                )
        self._emit_response(response)
        return response

    def reinitialize_workspace(self) -> dict[str, Any]:
        """Reset the shared workspace configuration."""

        return self._client.reinitialize_workspace()

    def dump_context(self, destination: Path) -> Path:
        """Write the active session's regenerated inference context to JSON."""

        if not self.session_id:
            raise InterfaceError("No active session exists.")
        try:
            from aiix.inference_context import dump_session_inference_context

            return dump_session_inference_context(
                self.config.workspace,
                self.session_id,
                destination,
            )
        except (OSError, RuntimeError, ValueError) as exc:
            raise InterfaceError(f"Could not dump session context: {exc}") from exc

    def _emit_response(self, response: InterfaceResponse) -> None:
        """Emit one frontend-local response on the shared output plane."""

        self._client.bus.emit_response(response.to_dict())

    def _dispatch(self, parsed: ParsedInput) -> InterfaceResponse:
        """Execute one parsed input through the correct protocol path."""

        if parsed.kind is InputKind.EMPTY:
            return error_response(parsed.raw_input, "Empty input.", code="EMPTY_INPUT")

        if (
            self._awaiting_model_selection
            and parsed.kind is InputKind.CONVERSATION
            and not parsed.escaped
        ):
            try:
                selected = self.select_model(parsed.content)
            except InterfaceError as exc:
                return error_response(
                    parsed.raw_input,
                    str(exc),
                    code="INVALID_MODEL_SELECTION",
                )
            return command_response(
                parsed.raw_input,
                f"Model selected: {selected['model']}",
                data=selected,
            )

        if parsed.kind is InputKind.INTERNAL_COMMAND:
            return self._dispatch_internal_command(parsed)
        if parsed.kind is InputKind.TERMINAL_COMMAND:
            return self._terminal_runner(parsed.raw_input, parsed.content)
        return self._dispatch_conversation(parsed)

    def _dispatch_conversation(self, parsed: ParsedInput) -> InterfaceResponse:
        """Turn plain language into a typed run event through the backend client."""

        try:
            request_id = self._client.send_message(parsed.content)
        except InterfaceError as exc:
            return error_response(parsed.raw_input, str(exc), code="SEND_FAILED")
        return conversation_response(parsed.raw_input, request_id, self.session_id)

    def _dispatch_internal_command(self, parsed: ParsedInput) -> InterfaceResponse:
        """Resolve and execute one shared `/` command."""

        command = self._commands.get(parsed.command_name)
        if command is None:
            return error_response(
                parsed.raw_input,
                f"Unknown command: /{parsed.command_name}. Type /help for a list.",
                code="UNKNOWN_COMMAND",
            )

        context = CommandContext(
            protocol=self,
            name=parsed.command_name,
            argument=parsed.argument,
            raw_input=parsed.raw_input,
        )
        try:
            return command.handler(context)
        except InterfaceError as exc:
            return error_response(parsed.raw_input, str(exc), code="COMMAND_FAILED")
