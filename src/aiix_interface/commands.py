"""Input parsing, command dispatch, and the structured response model.

`InterfaceProtocol.handle_input(text)` turns one line of user input into an
`InterfaceResponse` — a structured, JSON-serializable result with named sections
(`status`, `message`, `data`) that a frontend renders. This module holds the
pieces that dispatch relies on:

- `InterfaceResponse` and its builders (the return contract)
- the internal-command registry (`/` commands) and the built-in handlers
- terminal-command execution (`!` commands)

Input is classified by its leading symbol:

- no prefix -> a conversation message sent to the application core
- `/` prefix -> an internal command (executed, or an `UNKNOWN_COMMAND` error)
- `!` prefix -> a terminal command run in the local shell
- `//` / `!!` -> an escape: a literal message starting with `/` or `!`

The layer only *produces* the structured result; presentation (colors, layout)
stays in the frontend.
"""

from __future__ import annotations

import subprocess
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

INTERFACE_SCHEMA_VERSION = "0.1"


@dataclass
class InterfaceResponse:
    """One structured result of handling input, ready to serialize to JSON.

    Sections:
    - `status`: `{ok, code, detail}` — machine-readable outcome
    - `message`: `{role, text}` — the human-facing content to display
    - `data`: kind-specific structured payload (request ids, command output, …)
    - `directive`: an optional frontend action (`quit`, `clear`)
    """

    kind: str
    status: dict[str, Any]
    message: dict[str, Any]
    data: dict[str, Any] = field(default_factory=dict)
    directive: str | None = None
    input: str = ""

    def to_dict(self) -> dict[str, Any]:
        """Return the JSON-object form with a stable section layout."""

        return {
            "schema_version": INTERFACE_SCHEMA_VERSION,
            "kind": self.kind,
            "input": self.input,
            "status": self.status,
            "message": self.message,
            "data": self.data,
            "directive": self.directive,
        }

    def to_json(self) -> str:
        """Return the response serialized as a JSON string."""

        import json

        return json.dumps(self.to_dict(), ensure_ascii=True)


def _status(ok: bool, code: str, detail: str | None = None) -> dict[str, Any]:
    """Build one status section."""

    section: dict[str, Any] = {"ok": ok, "code": code}
    if detail:
        section["detail"] = detail
    return section


def _message(role: str, text: str) -> dict[str, Any]:
    """Build one message section."""

    return {"role": role, "text": text}


def conversation_response(raw_input: str, request_id: str, session_id: str | None) -> InterfaceResponse:
    """Build the ack for a conversation message dispatched to the core.

    The assistant reply arrives asynchronously through the observer, so this is
    only an acknowledgement that the turn was sent.
    """

    return InterfaceResponse(
        kind="conversation",
        status=_status(True, "DISPATCHED"),
        message=_message("user", ""),
        data={"request_id": request_id, "session_id": session_id},
        input=raw_input,
    )


def command_response(
    raw_input: str,
    text: str,
    *,
    role: str = "system",
    code: str = "OK",
    data: dict[str, Any] | None = None,
    directive: str | None = None,
) -> InterfaceResponse:
    """Build a successful internal-command result."""

    return InterfaceResponse(
        kind="internal_command",
        status=_status(True, code),
        message=_message(role, text),
        data=data or {},
        directive=directive,
        input=raw_input,
    )


def error_response(
    raw_input: str,
    text: str,
    *,
    code: str,
    kind: str = "error",
    data: dict[str, Any] | None = None,
) -> InterfaceResponse:
    """Build an error result (unknown command, failed send, bad terminal call)."""

    return InterfaceResponse(
        kind=kind,
        status=_status(False, code, detail=text),
        message=_message("error", text),
        data=data or {},
        input=raw_input,
    )


def terminal_response(
    raw_input: str,
    command: str,
    return_code: int,
    stdout: str,
    stderr: str,
) -> InterfaceResponse:
    """Build the result of one executed terminal command."""

    combined = stdout
    if stderr:
        combined = f"{stdout}{stderr}" if stdout else stderr
    ok = return_code == 0
    return InterfaceResponse(
        kind="terminal_command",
        status=_status(ok, "OK" if ok else "COMMAND_FAILED", detail=f"exit {return_code}"),
        message=_message("output", combined.rstrip("\n")),
        data={
            "command": command,
            "return_code": return_code,
            "stdout": stdout,
            "stderr": stderr,
        },
        input=raw_input,
    )


def run_terminal_command(
    raw_input: str,
    command: str,
    cwd: str | None = None,
    timeout: float | None = None,
) -> InterfaceResponse:
    """Run one `!` command in the local shell and capture its output.

    stdin is detached (`DEVNULL`) so an interactive command cannot steal the
    frontend's own input or hang waiting on the terminal.
    """

    if not command.strip():
        return error_response(
            raw_input, "Empty terminal command.", code="EMPTY_COMMAND", kind="terminal_command"
        )

    try:
        completed = subprocess.run(
            command,
            shell=True,
            cwd=cwd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return error_response(
            raw_input,
            f"Terminal command timed out after {timeout}s.",
            code="TERMINAL_TIMEOUT",
            kind="terminal_command",
            data={"command": command},
        )
    except OSError as exc:
        return error_response(
            raw_input,
            f"Failed to run terminal command: {exc}",
            code="TERMINAL_ERROR",
            kind="terminal_command",
            data={"command": command},
        )

    return terminal_response(
        raw_input,
        command=command,
        return_code=completed.returncode,
        stdout=completed.stdout or "",
        stderr=completed.stderr or "",
    )


# -- Internal command registry -------------------------------------------------


@dataclass
class CommandContext:
    """Everything a command handler needs to act and build a response."""

    protocol: Any  # InterfaceProtocol; typed loosely to avoid an import cycle
    name: str
    argument: str
    raw_input: str


CommandHandler = Callable[[CommandContext], InterfaceResponse]


@dataclass
class InternalCommand:
    """One registered `/` command."""

    name: str
    handler: CommandHandler
    summary: str = ""


class CommandRegistry:
    """Hold the internal commands a frontend or the layer registers."""

    def __init__(self) -> None:
        """Create an empty registry."""

        self._commands: dict[str, InternalCommand] = {}

    def register(self, name: str, handler: CommandHandler, summary: str = "") -> None:
        """Register (or replace) one internal command by name."""

        self._commands[name] = InternalCommand(name=name, handler=handler, summary=summary)

    def get(self, name: str) -> InternalCommand | None:
        """Return one command by name, or None when it does not exist."""

        return self._commands.get(name)

    def all(self) -> list[InternalCommand]:
        """Return the registered commands in stable name order."""

        return [self._commands[name] for name in sorted(self._commands)]


def build_default_registry() -> CommandRegistry:
    """Return a registry pre-loaded with the built-in internal commands."""

    registry = CommandRegistry()
    registry.register("help", _cmd_help, "List internal commands.")
    registry.register("stop", _cmd_stop, "Interrupt the active run.")
    registry.register("status", _cmd_status, "Show session, run, and key status.")
    registry.register("api", _cmd_api, "Set or clear the model API key: /api <key>.")
    registry.register("model", _cmd_model, "List or select a configured model.")
    registry.register("reinit", _cmd_reinit, "Recreate the .aiix workspace (reset config).")
    registry.register("exit", _cmd_exit, "Quit the frontend.")
    registry.register("quit", _cmd_exit, "Quit the frontend.")
    registry.register("q", _cmd_exit, "Quit the frontend.")
    registry.register("clear", _cmd_clear, "Clear the screen.")
    return registry


def _cmd_help(ctx: CommandContext) -> InterfaceResponse:
    """List the available internal commands and the terminal-command hint."""

    commands = ctx.protocol.list_commands()
    lines = ["Available commands:"]
    lines.extend(f"  /{command.name} - {command.summary}" for command in commands)
    lines.append("  !<cmd>    - run a terminal command in the local shell")
    return command_response(
        ctx.raw_input,
        "\n".join(lines),
        data={"commands": [{"name": c.name, "summary": c.summary} for c in commands]},
    )


def _cmd_stop(ctx: CommandContext) -> InterfaceResponse:
    """Interrupt the active run, if any."""

    if ctx.protocol.has_active_work():
        ctx.protocol.interrupt_run()
        return command_response(ctx.raw_input, "Interrupting the active run.", data={"command": "stop"})
    return command_response(ctx.raw_input, "Nothing is running.", data={"command": "stop"})


def _cmd_status(ctx: CommandContext) -> InterfaceResponse:
    """Report session, run, and secret status.

    All fields are read client-side so the command never blocks on the output
    plane while the frontend's renderer is draining it. Key presence comes from the
    local vault; the orchestrator's own view is available at startup instead.
    """

    client = ctx.protocol
    running = client.has_active_work()
    has_key = client.has_stored_api_key() or bool(getattr(client.config, "api_key", None))
    key_state = "set" if has_key else "not set"
    lines = [
        f"session: {client.session_id or '(none)'}",
        f"run:     {'active' if running else 'idle'}",
        f"model:   {client.current_model}",
        f"api key: {key_state}",
        f"store:   {client.secret_store_label}",
    ]
    return command_response(
        ctx.raw_input,
        "\n".join(lines),
        data={
            "session_id": client.session_id,
            "running": running,
            "model": client.current_model,
            "api_key_set": has_key,
        },
    )


def _cmd_api(ctx: CommandContext) -> InterfaceResponse:
    """Set or clear the model API key through the layer's secret handling."""

    status = ctx.protocol.set_secret(ctx.argument.strip())
    if not status.get("is_set"):
        return command_response(ctx.raw_input, "API key cleared.", data={"secret": status})
    if status.get("persisted"):
        text = f"API key saved to {status.get('store')}; it will load automatically next time."
    else:
        text = "API key set for this session (not persisted)."
    return command_response(ctx.raw_input, text, data={"secret": status})


def _cmd_model(ctx: CommandContext) -> InterfaceResponse:
    """List configured models or select one by number/name."""

    argument = ctx.argument.strip()
    if argument:
        selection = ctx.protocol.select_model(argument)
        return command_response(
            ctx.raw_input,
            f"Model selected: {selection['model']}",
            data=selection,
        )

    models = ctx.protocol.available_models()
    current = ctx.protocol.current_model
    if not models:
        return error_response(
            ctx.raw_input,
            "No models are configured.",
            code="NO_MODELS",
            kind="internal_command",
        )
    ctx.protocol.begin_model_selection()
    lines = ["Available models:"]
    for index, name in enumerate(models, start=1):
        marker = " (current)" if name == current else ""
        lines.append(f"  {index}. {name}{marker}")
    lines.append("Enter a model number to select it.")
    return command_response(
        ctx.raw_input,
        "\n".join(lines),
        data={"models": models, "current": current, "awaiting_selection": True},
    )


def _cmd_reinit(ctx: CommandContext) -> InterfaceResponse:
    """Recreate the `.aiix` workspace, resetting config.json to the initial one."""

    info = ctx.protocol.reinitialize_workspace()
    lines = [
        f"Workspace ready at {info.get('workspace')}:",
        "  config.json: reset to initial",
        f"  sessions/:   {info.get('sessions_dir')}",
        f"  temp/:       {info.get('temp_dir')}",
    ]
    return command_response(ctx.raw_input, "\n".join(lines), data=info)


def _cmd_exit(ctx: CommandContext) -> InterfaceResponse:
    """Ask the frontend to quit."""

    return command_response(ctx.raw_input, "", directive="quit")


def _cmd_clear(ctx: CommandContext) -> InterfaceResponse:
    """Ask the frontend to clear the screen."""

    return command_response(ctx.raw_input, "", directive="clear")
