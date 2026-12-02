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
- `/` prefix -> an internal command, including dotted subcommands
  (`/parent.subcommand`)
- `!` prefix -> a terminal command run in the local shell
- `//` / `!!` -> an escape: a literal message starting with `/` or `!`

The layer only *produces* the structured result; presentation (colors, layout)
stays in the frontend.
"""

from __future__ import annotations

import json
import math
import shlex
import subprocess
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from aiix_interface.context_usage import context_status_label

INTERFACE_SCHEMA_VERSION = "0.1"
# Where /debug.dump_topic_context writes when no path is given.
DEFAULT_TOPIC_CONTEXT_DUMP = "_topic_ctx.json"


@dataclass
class InterfaceResponse:
    """One structured result of handling input, ready to serialize to JSON.

    Sections:
    - `status`: `{ok, code, detail}` — machine-readable outcome
    - `message`: `{role, text}` — the human-facing content to display
    - `data`: kind-specific structured payload (signatures, command output, …)
    - `directive`: an optional frontend action (`quit`, `clear`, `interact`)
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


def conversation_response(raw_input: str, signature: str, session_id: str | None) -> InterfaceResponse:
    """Build the ack for a conversation message dispatched to the core.

    The assistant reply arrives asynchronously through the observer, so this is
    only an acknowledgement that the turn was sent.
    """

    return InterfaceResponse(
        kind="conversation",
        status=_status(True, "DISPATCHED"),
        message=_message("user", ""),
        data={"signature": signature, "session_id": session_id},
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

    @property
    def path(self) -> tuple[str, ...]:
        """Return the dotted command name as hierarchical path segments."""

        return tuple(self.name.split("."))


class CommandRegistry:
    """Hold the internal commands a frontend or the layer registers."""

    def __init__(self) -> None:
        """Create an empty registry."""

        self._commands: dict[str, InternalCommand] = {}

    def register(self, name: str, handler: CommandHandler, summary: str = "") -> None:
        """Register (or replace) one internal command by name."""

        normalized = self._normalize_name(name)
        self._commands[normalized] = InternalCommand(
            name=normalized,
            handler=handler,
            summary=summary,
        )

    def get(self, name: str) -> InternalCommand | None:
        """Return one command by name, or None when it does not exist."""

        try:
            normalized = self._normalize_name(name)
        except ValueError:
            return None
        return self._commands.get(normalized)

    def all(self) -> list[InternalCommand]:
        """Return the registered commands in stable name order."""

        return [self._commands[name] for name in sorted(self._commands)]

    def first_segments(self) -> list[str]:
        """Return each distinct first path segment in stable order.

        This is what `/help` lists: the command *families* a user chooses between,
        rather than every leaf under all of them. A family may or may not have a
        command registered at its own name -- `runtime` does, `core` does not.
        """

        return sorted({name.split(".", 1)[0] for name in self._commands})

    def descendants(self, parent: str) -> list[InternalCommand]:
        """Return every command at or below one dotted prefix, in name order.

        Unlike `children`, this reaches the whole family at any depth, which is what
        `<name> --help` shows.
        """

        try:
            normalized = self._normalize_name(parent)
        except ValueError:
            return []
        prefix = normalized + "."
        return [
            self._commands[name]
            for name in sorted(self._commands)
            if name == normalized or name.startswith(prefix)
        ]

    def children(self, parent: str) -> list[InternalCommand]:
        """Return the direct subcommands registered below one parent command."""

        try:
            normalized = self._normalize_name(parent)
        except ValueError:
            return []
        parent_depth = normalized.count(".")
        prefix = normalized + "."
        return [
            self._commands[name]
            for name in sorted(self._commands)
            if name.startswith(prefix) and name.count(".") == parent_depth + 1
        ]

    @staticmethod
    def _normalize_name(name: str) -> str:
        """Validate and normalize a dotted command name."""

        normalized = name.strip().lower()
        if not normalized or any(not segment for segment in normalized.split(".")):
            raise ValueError(f"Invalid command name: {name!r}")
        return normalized


def build_default_registry() -> CommandRegistry:
    """Return a registry pre-loaded with the built-in internal commands."""

    registry = CommandRegistry()
    registry.register("help", _cmd_help, "List internal commands.")
    registry.register("stop", _cmd_stop, "Interrupt the active run.")
    registry.register(
        "compact",
        _cmd_compact,
        "Compact the conversation context now (summarize earlier turns).",
    )
    registry.register("status", _cmd_status, "Show session, run, and key status.")
    registry.register(
        "orchestrator.status",
        _cmd_orchestrator_status,
        "Show every runtime and module the orchestrator manages.",
    )
    registry.register(
        "tool.confirm",
        _cmd_tool_confirm,
        "Resolve a paused tool call: /tool.confirm <signature> <approve|reject>.",
    )
    registry.register("runtime", _cmd_runtime, "Show runtime-control subcommands.")
    registry.register("temp", _cmd_temp, "Show temp-storage subcommands.")
    registry.register("temp.status", _cmd_temp_status, "Show temp usage and cleanup capacity.")
    registry.register(
        "temp.cleanup",
        _cmd_temp_cleanup,
        "Delete eligible inactive temp artifacts after confirmation.",
    )
    registry.register(
        "jobs.recover",
        _cmd_jobs_recover,
        "Recover or discard unfinished shell jobs from an earlier AIIX run.",
    )
    registry.register("cost", _cmd_cost, "Show organization-cost subcommands.")
    registry.register(
        "cost.today",
        _cmd_cost_today,
        "Show today's organization spend from provider admin APIs.",
    )
    registry.register("runtime.list", _cmd_runtime_list, "List session runtimes.")
    registry.register(
        "runtime.status",
        _cmd_runtime_status,
        "Show one runtime: /runtime.status <runtime_id>.",
    )
    registry.register(
        "runtime.cancel",
        _cmd_runtime_cancel,
        "Cancel current runtime work: /runtime.cancel <runtime_id>.",
    )
    registry.register(
        "runtime.instruction",
        _cmd_runtime_instruction,
        "Send an instruction: /runtime.instruction <runtime_id> <message>.",
    )
    registry.register(
        "runtime.watch",
        _cmd_runtime_watch,
        "Watch lifecycle updates: /runtime.watch [runtime_id|all].",
    )
    registry.register(
        "runtime.unwatch",
        _cmd_runtime_unwatch,
        "Stop lifecycle updates: /runtime.unwatch [runtime_id|all].",
    )
    registry.register("secret", _cmd_secret, "Show secret-management subcommands.")
    registry.register("secret.list", _cmd_secret_list, "List configured secret item names.")
    registry.register(
        "secret.clear",
        _cmd_secret_clear,
        "Clear a configured secret: /secret.clear <item_name>.",
    )
    registry.register(
        "secret.set",
        _cmd_secret_set,
        "Set a configured secret: /secret.set <item_name> <value>.",
    )
    registry.register("model", _cmd_model, "List or select a configured model.")
    registry.register(
        "core.list_tool_call",
        _cmd_core_list_tool_call,
        "List every implemented direct core tool call.",
    )
    registry.register(
        "debug.context.dump",
        _cmd_debug_context_dump,
        "Dump the canonical internal context: /debug.context.dump [file_path].",
    )
    registry.register(
        "debug.context.show",
        _cmd_debug_context_show,
        "Open a live, foldable browser view of each agent's canonical context.",
    )
    registry.register(
        "debug.context.stop",
        _cmd_debug_context_stop,
        "Stop the live context viewer started by /debug.context.show.",
    )
    registry.register(
        "debug.memory.show",
        _cmd_debug_memory_show,
        "Open a live, foldable browser view of the shared memory file.",
    )
    registry.register(
        "debug.memory.stop",
        _cmd_debug_memory_stop,
        "Stop the live memory viewer started by /debug.memory.show.",
    )
    registry.register(
        "debug.xlibrary.show",
        _cmd_debug_xlibrary_show,
        "Open a live, foldable browser view of the xlibrary document library.",
    )
    registry.register(
        "debug.xlibrary.stop",
        _cmd_debug_xlibrary_stop,
        "Stop the live library viewer started by /debug.xlibrary.show.",
    )
    registry.register(
        "agent.dump_context",
        _cmd_agent_dump_context,
        "Dump each agent's canonical context: /agent.dump_context <path>.",
    )
    registry.register(
        "agent.dump_model_context",
        _cmd_agent_dump_model_context,
        "Dump the provider request payloads: /agent.dump_model_context <path>.",
    )
    registry.register(
        "debug.dump_topic_context",
        _cmd_debug_dump_topic_context,
        "Dump the topic frame and graph: /debug.dump_topic_context [path].",
    )
    registry.register(
        "debug.history.dump",
        _cmd_debug_history_dump,
        "Dump the conversation panel: /debug.history.dump [file_path].",
    )
    registry.register(
        "debug.dump",
        _cmd_debug_dump,
        "Bundle session, config, and chat history: /debug.dump [folder_path].",
    )
    registry.register(
        "debug.make_replay",
        _cmd_debug_make_replay,
        "Create a deterministic workflow replay: /debug.make_replay <test_name>.",
    )
    registry.register("reinit", _cmd_reinit, "Recreate the .aiix workspace (reset config).")
    registry.register("exit", _cmd_exit, "Quit the frontend.")
    registry.register("quit", _cmd_exit, "Quit the frontend.")
    registry.register("q", _cmd_exit, "Quit the frontend.")
    registry.register("clear", _cmd_clear, "Clear the screen.")
    return registry


def _cmd_help(ctx: CommandContext) -> InterfaceResponse:
    """List the first-level command families and the terminal-command hint.

    A flat list of every leaf grew past the point of being readable, so `/help`
    answers "what kinds of command exist" and `<family> --help` answers "what is in
    this one". An undotted command that owns no family -- `/status`, `/model` -- is
    shown as itself, since there is nothing to expand into.
    """

    entries: list[dict[str, object]] = []
    for segment in ctx.protocol.list_command_families():
        family = ctx.protocol.list_command_family(segment)
        if len(family) == 1 and family[0].name == segment:
            entries.append(
                {
                    "name": segment,
                    "summary": family[0].summary,
                    "command_count": 1,
                }
            )
            continue
        own = next((command for command in family if command.name == segment), None)
        count = len(family)
        summary = (
            own.summary
            if own is not None
            else f"{count} command{'' if count == 1 else 's'}"
        )
        entries.append(
            {
                "name": segment,
                "summary": f"{summary} (/{segment} --help)",
                "command_count": len(family),
            }
        )

    lines = ["Available commands:"]
    lines.extend(f"  /{entry['name']} - {entry['summary']}" for entry in entries)
    lines.append("  !<cmd>    - run a terminal command in the local shell")
    return command_response(
        ctx.raw_input,
        "\n".join(lines),
        data={"commands": entries},
    )


def _cmd_stop(ctx: CommandContext) -> InterfaceResponse:
    """Interrupt the active run, if any."""

    if ctx.protocol.has_active_work():
        ctx.protocol.interrupt_run()
        return command_response(ctx.raw_input, "Interrupting the active run.", data={"command": "stop"})
    return command_response(ctx.raw_input, "Nothing is running.", data={"command": "stop"})


def _cmd_compact(ctx: CommandContext) -> InterfaceResponse:
    """Compact the session's context now; the result arrives as a run response."""

    if ctx.argument.strip():
        return error_response(
            ctx.raw_input,
            "/compact does not accept arguments.",
            code="INVALID_ARGUMENT",
            kind="internal_command",
        )
    if ctx.protocol.has_active_work():
        return error_response(
            ctx.raw_input,
            "A run is active; wait for it to finish or type /stop, then /compact.",
            code="BUSY",
            kind="internal_command",
        )
    signature = ctx.protocol.compact_context()
    return command_response(
        ctx.raw_input,
        "Compacting the context...",
        code="COMPACTING",
        data={"command": "compact", "signature": signature},
    )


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
    conversation = client.conversation_status
    context_tokens = conversation.get("context_tokens")
    context_window = conversation.get("context_window_tokens")
    context_label = context_status_label(context_tokens, context_window)
    lines = [
        f"session: {client.session_id or '(none)'}",
        f"run:     {'active' if running else 'idle'}",
        f"model:   {client.current_model}",
        f"context: {context_label.removeprefix('ctx ') or 'not measured yet'}",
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
            "context_tokens": context_tokens,
            "context_window_tokens": context_window,
            "api_key_set": has_key,
        },
    )


def _cmd_orchestrator_status(ctx: CommandContext) -> InterfaceResponse:
    """Request the orchestrator status summary without blocking the output consumer."""

    if ctx.argument.strip():
        return error_response(
            ctx.raw_input,
            "Usage: /orchestrator.status.",
            code="INVALID_ARGUMENT",
            kind="internal_command",
        )
    signature = ctx.protocol.orchestrator_status()
    return command_response(
        ctx.raw_input,
        "Orchestrator status requested.",
        code="ORCHESTRATOR_STATUS_REQUESTED",
        data={"signature": signature, "action": "status"},
    )


def _cmd_tool_confirm(ctx: CommandContext) -> InterfaceResponse:
    """Send one backend tool-confirmation decision by opaque signature."""

    parts = ctx.argument.split(maxsplit=2)
    if len(parts) < 2 or parts[1].lower() not in {"approve", "reject"}:
        return error_response(
            ctx.raw_input,
            "Usage: /tool.confirm <signature> <approve|reject> [reason].",
            code="INVALID_ARGUMENT",
            kind="internal_command",
        )
    signature, decision = parts[0], parts[1].lower()
    rejection_reason = parts[2].strip() if len(parts) == 3 and parts[2].strip() else None
    lifecycle_signature = ctx.protocol.confirm_tool(
        signature,
        decision,
        rejection_reason,
    )
    return command_response(
        ctx.raw_input,
        f"Tool confirmation {decision} submitted for {signature}.",
        data={
            "signature": signature,
            "decision": decision,
            "lifecycle_signature": lifecycle_signature,
        },
    )


def _cmd_runtime(ctx: CommandContext) -> InterfaceResponse:
    """Show the shared runtime-control command family."""

    if ctx.argument.strip():
        return error_response(
            ctx.raw_input,
            "/runtime does not accept arguments. Use one of its subcommands.",
            code="INVALID_ARGUMENT",
            kind="internal_command",
        )
    subcommands = ctx.protocol.list_subcommands("runtime")
    lines = ["Runtime commands:"]
    lines.extend(f"  /{command.name} - {command.summary}" for command in subcommands)
    return command_response(
        ctx.raw_input,
        "\n".join(lines),
        data={
            "parent": "runtime",
            "subcommands": [
                {"name": command.name, "summary": command.summary}
                for command in subcommands
            ],
        },
    )


def _cmd_temp(ctx: CommandContext) -> InterfaceResponse:
    """Show the temp-storage command family."""

    if ctx.argument.strip():
        return error_response(
            ctx.raw_input,
            "/temp does not accept arguments. Use one of its subcommands.",
            code="INVALID_ARGUMENT",
            kind="internal_command",
        )
    subcommands = ctx.protocol.list_subcommands("temp")
    return command_response(
        ctx.raw_input,
        "Temp commands:\n" + "\n".join(
            f"  /{command.name} - {command.summary}" for command in subcommands
        ),
        data={
            "parent": "temp",
            "subcommands": [
                {"name": command.name, "summary": command.summary}
                for command in subcommands
            ],
        },
    )


def _cmd_temp_status(ctx: CommandContext) -> InterfaceResponse:
    """Request temp usage without blocking the frontend output consumer."""

    if ctx.argument.strip():
        return error_response(
            ctx.raw_input,
            "Usage: /temp.status.",
            code="INVALID_ARGUMENT",
            kind="internal_command",
        )
    signature = ctx.protocol.temp_status()
    return command_response(
        ctx.raw_input,
        "Temp storage status requested.",
        code="TEMP_REQUESTED",
        data={"signature": signature, "action": "status"},
    )


def _cmd_cost(ctx: CommandContext) -> InterfaceResponse:
    """Show help for the organization-cost command family."""

    subcommands = ctx.protocol.list_subcommands("cost")
    return command_response(
        ctx.raw_input,
        "Cost commands:\n" + "\n".join(
            f"  /{command.name} - {command.summary}" for command in subcommands
        ),
        data={
            "parent": "cost",
            "subcommands": [
                {"name": command.name, "summary": command.summary}
                for command in subcommands
            ],
        },
    )


def _cmd_cost_today(ctx: CommandContext) -> InterfaceResponse:
    """Request today's organization spend without blocking the output consumer."""

    if ctx.argument.strip():
        return error_response(
            ctx.raw_input,
            "Usage: /cost.today.",
            code="INVALID_ARGUMENT",
            kind="internal_command",
        )
    signature = ctx.protocol.cost_today()
    return command_response(
        ctx.raw_input,
        "Organization cost requested.",
        code="COST_REQUESTED",
        data={"signature": signature, "action": "cost today"},
    )


def _cmd_jobs_recover(ctx: CommandContext) -> InterfaceResponse:
    """Ask again about unfinished jobs an earlier run left, when none was answered."""

    if ctx.argument.strip():
        return error_response(
            ctx.raw_input,
            "Usage: /jobs.recover.",
            code="INVALID_ARGUMENT",
            kind="internal_command",
        )
    response = ctx.protocol.job_recovery_prompt()
    if response is not None:
        return response
    return command_response(
        ctx.raw_input,
        "No background jobs from an earlier AIIX run need recovery.",
        code="NOTHING_TO_RECOVER",
    )


def _cmd_temp_cleanup(ctx: CommandContext) -> InterfaceResponse:
    """Ask before deleting all safely eligible inactive temp artifacts."""

    if ctx.argument.strip():
        return error_response(
            ctx.raw_input,
            "Usage: /temp.cleanup.",
            code="INVALID_ARGUMENT",
            kind="internal_command",
        )

    def confirmed() -> InterfaceResponse:
        signature = ctx.protocol.cleanup_temp()
        return command_response(
            ctx.raw_input,
            "Temp cleanup requested.",
            code="TEMP_CLEANUP_REQUESTED",
            data={
                "signature": signature,
                "action": "temp cleanup",
                "confirmed": True,
            },
        )

    return ctx.protocol.request_confirmation(
        raw_input=ctx.raw_input,
        prompt=(
            "Delete every inactive temp artifact that is safe to reclaim? "
            "Live work, pending notifications, and invalid artifacts are protected."
        ),
        action="temp cleanup",
        on_confirm=confirmed,
    )


def _cmd_runtime_list(ctx: CommandContext) -> InterfaceResponse:
    """Request a session-scoped runtime tree without blocking the renderer."""

    if ctx.argument.strip():
        return _runtime_usage(ctx, "Usage: /runtime.list.")
    return _runtime_requested(ctx, "list", ctx.protocol.list_runtimes())


def _cmd_runtime_status(ctx: CommandContext) -> InterfaceResponse:
    """Request one runtime's current lifecycle snapshot."""

    runtime_id = ctx.argument.strip()
    if not runtime_id or len(runtime_id.split()) != 1:
        return _runtime_usage(ctx, "Usage: /runtime.status <runtime_id>.")
    return _runtime_requested(
        ctx,
        "status",
        ctx.protocol.runtime_status(runtime_id),
        runtime_id,
    )


def _cmd_runtime_cancel(ctx: CommandContext) -> InterfaceResponse:
    """Cancel current work while preserving session-lifetime runtime hosts."""

    runtime_id = ctx.argument.strip()
    if not runtime_id or len(runtime_id.split()) != 1:
        return _runtime_usage(ctx, "Usage: /runtime.cancel <runtime_id>.")
    return _runtime_requested(
        ctx,
        "cancel",
        ctx.protocol.cancel_runtime(runtime_id),
        runtime_id,
    )


def _cmd_runtime_instruction(ctx: CommandContext) -> InterfaceResponse:
    """Queue a domain instruction on a runtime accepting safe-checkpoint input."""

    parts = ctx.argument.split(maxsplit=1)
    if len(parts) != 2 or not parts[1].strip():
        return _runtime_usage(
            ctx,
            "Usage: /runtime.instruction <runtime_id> <message>.",
        )
    runtime_id, content = parts[0], parts[1].strip()
    return _runtime_requested(
        ctx,
        "instruction",
        ctx.protocol.instruct_runtime(runtime_id, content),
        runtime_id,
    )


def _cmd_runtime_watch(ctx: CommandContext) -> InterfaceResponse:
    """Subscribe to one runtime or every runtime in the active session."""

    argument = ctx.argument.strip()
    if len(argument.split()) > 1:
        return _runtime_usage(ctx, "Usage: /runtime.watch [runtime_id|all].")
    runtime_id = None if not argument or argument.lower() == "all" else argument
    return _runtime_requested(
        ctx,
        "watch",
        ctx.protocol.subscribe_runtime(runtime_id, enabled=True),
        runtime_id,
    )


def _cmd_runtime_unwatch(ctx: CommandContext) -> InterfaceResponse:
    """Remove one runtime lifecycle subscription or every session subscription."""

    argument = ctx.argument.strip()
    if len(argument.split()) > 1:
        return _runtime_usage(ctx, "Usage: /runtime.unwatch [runtime_id|all].")
    runtime_id = None if not argument or argument.lower() == "all" else argument
    return _runtime_requested(
        ctx,
        "unwatch",
        ctx.protocol.subscribe_runtime(runtime_id, enabled=False),
        runtime_id,
    )


def _runtime_requested(
    ctx: CommandContext,
    action: str,
    signature: str,
    runtime_id: str | None = None,
) -> InterfaceResponse:
    """Build the immediate acknowledgement for an asynchronous runtime command."""

    target = f" for {runtime_id}" if runtime_id else ""
    return command_response(
        ctx.raw_input,
        f"Runtime {action} requested{target}.",
        code="RUNTIME_REQUESTED",
        data={"action": action, "runtime_id": runtime_id, "signature": signature},
    )


def _runtime_usage(ctx: CommandContext, message: str) -> InterfaceResponse:
    """Return consistent runtime-command argument validation."""

    return error_response(
        ctx.raw_input,
        message,
        code="INVALID_ARGUMENT",
        kind="internal_command",
    )


def _cmd_secret(ctx: CommandContext) -> InterfaceResponse:
    """Show help for the secret command family."""

    if ctx.argument.strip():
        return error_response(
            ctx.raw_input,
            "/secret does not accept arguments. Use one of its subcommands.",
            code="INVALID_ARGUMENT",
            kind="internal_command",
        )
    subcommands = ctx.protocol.list_subcommands("secret")
    lines = ["Secret commands:"]
    lines.extend(f"  /{command.name} - {command.summary}" for command in subcommands)
    return command_response(
        ctx.raw_input,
        "\n".join(lines),
        data={
            "parent": "secret",
            "subcommands": [
                {"name": command.name, "summary": command.summary}
                for command in subcommands
            ],
        },
    )


def _cmd_secret_list(ctx: CommandContext) -> InterfaceResponse:
    """List configured secret names and whether each currently has a value."""

    if ctx.argument.strip():
        return error_response(
            ctx.raw_input,
            "/secret.list does not accept arguments.",
            code="INVALID_ARGUMENT",
            kind="internal_command",
        )
    names = ctx.protocol.available_secret_names()
    if not names:
        return error_response(
            ctx.raw_input,
            "No secret items are configured.",
            code="NO_SECRETS",
            kind="internal_command",
        )
    items = [{"name": name, "is_set": ctx.protocol.has_secret(name)} for name in names]
    lines = ["Secret items:"]
    lines.extend(
        f"  {item['name']} ({'set' if item['is_set'] else 'not set'})"
        for item in items
    )
    return command_response(ctx.raw_input, "\n".join(lines), data={"secrets": items})


def _cmd_secret_clear(ctx: CommandContext) -> InterfaceResponse:
    """Request confirmation before clearing one configured secret."""

    parts = ctx.argument.split()
    if len(parts) != 1:
        return error_response(
            ctx.raw_input,
            "Usage: /secret.clear <item_name>.",
            code="INVALID_ARGUMENT",
            kind="internal_command",
        )
    item_name = parts[0]
    if item_name not in ctx.protocol.available_secret_names():
        return _unknown_secret_response(ctx.raw_input, item_name)

    safe_input = f"/secret.clear {item_name}"
    protocol = ctx.protocol

    def clear_secret() -> InterfaceResponse:
        status = protocol.set_named_secret(item_name, "")
        return command_response(
            safe_input,
            f"Secret cleared: {item_name}.",
            data={"secret": status, "confirmed": True},
        )

    return protocol.request_confirmation(
        raw_input=safe_input,
        prompt=f"Clear secret '{item_name}'?",
        action="secret.clear",
        details={"item_name": item_name},
        on_confirm=clear_secret,
    )


def _cmd_secret_set(ctx: CommandContext) -> InterfaceResponse:
    """Set a named secret, confirming first when a value already exists."""

    parts = ctx.argument.split(maxsplit=1)
    if len(parts) != 2 or not parts[1].strip():
        safe_input = "/secret.set <redacted>" if ctx.argument.strip() else "/secret.set"
        return error_response(
            safe_input,
            "Usage: /secret.set <item_name> <value>.",
            code="INVALID_ARGUMENT",
            kind="internal_command",
        )
    item_name, value = parts[0], parts[1].strip()
    safe_input = f"/secret.set {item_name} <redacted>"
    if item_name not in ctx.protocol.available_secret_names():
        return _unknown_secret_response(safe_input, item_name)

    protocol = ctx.protocol

    def set_secret(confirmed: bool = False) -> InterfaceResponse:
        status = protocol.set_named_secret(item_name, value)
        return command_response(
            safe_input,
            f"Secret set: {item_name}.",
            data={"secret": status, "confirmed": confirmed},
        )

    if not protocol.has_secret(item_name):
        return set_secret()
    return protocol.request_confirmation(
        raw_input=safe_input,
        prompt=f"Secret '{item_name}' already has a value. Overwrite it?",
        action="secret.set",
        details={"item_name": item_name},
        on_confirm=lambda: set_secret(True),
    )


def _unknown_secret_response(raw_input: str, item_name: str) -> InterfaceResponse:
    """Return a consistent configured-secret lookup error."""

    return error_response(
        raw_input,
        f"Unknown secret item: {item_name}. Use /secret.list to see available names.",
        code="UNKNOWN_SECRET",
        kind="internal_command",
    )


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


def _cmd_core_list_tool_call(ctx: CommandContext) -> InterfaceResponse:
    """List all implemented direct tool-call commands."""

    if ctx.argument.strip():
        return error_response(
            ctx.raw_input,
            "/core.list_tool_call does not accept arguments.",
            code="INVALID_ARGUMENT",
            kind="internal_command",
        )
    description = ctx.protocol.available_tool_calls()
    raw_tools = description.get("tools", [])
    tools = [dict(tool) for tool in raw_tools if isinstance(tool, dict)]
    tools.sort(key=lambda tool: str(tool.get("name", "")))
    rendered_tools: list[dict[str, object]] = []
    lines = ["Available tool calls:"]
    for tool in tools:
        name = str(tool.get("name", ""))
        input_schema = tool.get("input_schema", {})
        schema = dict(input_schema) if isinstance(input_schema, dict) else {}
        positional_arguments = positional_tool_arguments(schema)
        signature_parts = [f"/core.tool_call.{name}"]
        signature_parts.extend(
            (
                f"<{argument['name']}>"
                if argument["required"]
                else f"[{argument['name']}]"
            )
            for argument in positional_arguments
        )
        signature = " ".join(signature_parts)
        lines.append(f"  {signature}")
        rendered_tools.append(
            {
                "name": name,
                "description": str(tool.get("description", "")),
                "command": f"/core.tool_call.{name}",
                "positional_arguments": positional_arguments,
                "input_schema": schema,
            }
        )
    return command_response(
        ctx.raw_input,
        "\n".join(lines),
        code="TOOL_CALLS_LISTED",
        data={
            "runtime_id": description.get("runtime_id"),
            "tools": rendered_tools,
        },
    )


def positional_tool_arguments(
    input_schema: dict[str, object],
) -> list[dict[str, object]]:
    """Describe the stable positional order derived from one tool schema."""

    raw_properties = input_schema.get("properties", {})
    properties = raw_properties if isinstance(raw_properties, dict) else {}
    raw_required = input_schema.get("required", [])
    required = (
        [str(name) for name in raw_required if isinstance(name, str)]
        if isinstance(raw_required, list)
        else []
    )
    ordered_names = required + [name for name in properties if name not in required]
    return [
        {
            "name": name,
            "required": name in required,
            "type": (
                properties[name].get("type", "string")
                if isinstance(properties.get(name), dict)
                else "string"
            ),
        }
        for name in ordered_names
    ]


def parse_tool_call_arguments(
    raw_argument: str,
    input_schema: dict[str, object],
) -> dict[str, object]:
    """Tokenize and coerce positional command arguments from a tool schema."""

    raw_properties = input_schema.get("properties", {})
    if not isinstance(raw_properties, dict):
        raise ValueError("Tool input schema properties must be an object.")
    raw_required = input_schema.get("required", [])
    if not isinstance(raw_required, list) or any(
        not isinstance(name, str) for name in raw_required
    ):
        raise ValueError("Tool input schema required must be an array of names.")
    required = list(raw_required)
    if any(name not in raw_properties for name in required):
        raise ValueError("Tool input schema requires an undeclared property.")
    ordered_names = required + [
        name for name in raw_properties if name not in required
    ]
    try:
        tokens = shlex.split(raw_argument, posix=True)
    except ValueError as exc:
        raise ValueError(f"Could not parse tool arguments: {exc}") from exc
    if len(tokens) < len(required):
        missing = required[len(tokens) :]
        raise ValueError("Missing required arguments: " + ", ".join(missing))
    if len(tokens) > len(ordered_names):
        raise ValueError(
            f"Expected at most {len(ordered_names)} arguments, got {len(tokens)}."
        )

    arguments: dict[str, object] = {}
    for name, token in zip(ordered_names, tokens, strict=False):
        raw_property_schema = raw_properties.get(name, {})
        property_schema = (
            raw_property_schema if isinstance(raw_property_schema, dict) else {}
        )
        arguments[name] = _coerce_tool_argument(name, token, property_schema)
    return arguments


def _coerce_tool_argument(
    name: str,
    token: str,
    property_schema: dict[str, object],
) -> object:
    """Coerce one positional token according to its JSON Schema type."""

    schema_type = property_schema.get("type", "string")
    if not isinstance(schema_type, str):
        raise ValueError(f"Argument '{name}' has an unsupported schema type.")
    try:
        if schema_type == "string":
            value: object = token
        elif schema_type == "integer":
            value = int(token, 10)
        elif schema_type == "number":
            value = float(token)
            if not math.isfinite(value):
                raise ValueError("number must be finite")
        elif schema_type == "boolean":
            normalized = token.lower()
            if normalized not in {"true", "false"}:
                raise ValueError("expected true or false")
            value = normalized == "true"
        elif schema_type == "null":
            if token.lower() != "null":
                raise ValueError("expected null")
            value = None
        elif schema_type in {"array", "object"}:
            value = json.loads(token)
            expected_type = list if schema_type == "array" else dict
            if not isinstance(value, expected_type):
                raise ValueError(f"expected a JSON {schema_type}")
        else:
            raise ValueError(f"unsupported type '{schema_type}'")
    except (ValueError, json.JSONDecodeError) as exc:
        raise ValueError(f"Invalid value for argument '{name}': {exc}") from exc

    enum_values = property_schema.get("enum")
    if isinstance(enum_values, list) and value not in enum_values:
        raise ValueError(
            f"Invalid value for argument '{name}'; expected one of {enum_values}."
        )
    return value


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


def _cmd_debug_context_dump(ctx: CommandContext) -> InterfaceResponse:
    """Dump all canonical agent contexts in the active session to JSON."""

    raw_path = ctx.argument.strip()
    if (
        len(raw_path) >= 2
        and raw_path[0] in {'"', "'"}
        and raw_path[-1] == raw_path[0]
    ):
        raw_path = raw_path[1:-1]
    destination = Path(raw_path) if raw_path else Path.cwd() / "ctx.json"
    written_path = ctx.protocol.dump_context(destination)
    return command_response(
        ctx.raw_input,
        f"Context dumped to: {written_path}",
        code="CONTEXT_DUMPED",
        data={"path": str(written_path), "session_id": ctx.protocol.session_id},
    )


def _cmd_debug_context_show(ctx: CommandContext) -> InterfaceResponse:
    """Start the live context viewer and point a browser at it."""

    info = ctx.protocol.show_context_viewer()
    lines = [
        f"Context viewer {'started' if info['started'] else 'running'} at: {info['url']}"
    ]
    if not info["opened"]:
        lines.append("Open the URL in a browser; it refreshes as the session changes.")
    if not ctx.protocol.session_id:
        lines.append("No active session yet; the view fills in once one starts.")
    return command_response(
        ctx.raw_input,
        "\n".join(lines),
        code="CONTEXT_VIEWER_STARTED",
        data={**info, "session_id": ctx.protocol.session_id},
    )


def _cmd_debug_context_stop(ctx: CommandContext) -> InterfaceResponse:
    """Stop the live context viewer."""

    stopped = ctx.protocol.stop_viewer("context")
    return command_response(
        ctx.raw_input,
        "Context viewer stopped." if stopped else "Context viewer is not running.",
        code="CONTEXT_VIEWER_STOPPED",
        data={"stopped": stopped},
    )


def _cmd_debug_memory_show(ctx: CommandContext) -> InterfaceResponse:
    """Start the live memory-file viewer and point a browser at it."""

    info = ctx.protocol.show_memory_viewer()
    lines = [
        f"Memory viewer {'started' if info['started'] else 'running'} at: {info['url']}"
    ]
    if not info["opened"]:
        lines.append("Open the URL in a browser; it refreshes as the memory file changes.")
    return command_response(
        ctx.raw_input,
        "\n".join(lines),
        code="MEMORY_VIEWER_STARTED",
        data=info,
    )


def _cmd_debug_memory_stop(ctx: CommandContext) -> InterfaceResponse:
    """Stop the live memory-file viewer."""

    stopped = ctx.protocol.stop_viewer("memory")
    return command_response(
        ctx.raw_input,
        "Memory viewer stopped." if stopped else "Memory viewer is not running.",
        code="MEMORY_VIEWER_STOPPED",
        data={"stopped": stopped},
    )


def _cmd_debug_xlibrary_show(ctx: CommandContext) -> InterfaceResponse:
    """Start the live xlibrary library viewer and point a browser at it."""

    info = ctx.protocol.show_xlibrary_viewer()
    lines = [
        f"Library viewer {'started' if info['started'] else 'running'} at: {info['url']}"
    ]
    if not info["opened"]:
        lines.append("Open the URL in a browser; it refreshes as the library changes.")
    return command_response(
        ctx.raw_input,
        "\n".join(lines),
        code="XLIBRARY_VIEWER_STARTED",
        data=info,
    )


def _cmd_debug_xlibrary_stop(ctx: CommandContext) -> InterfaceResponse:
    """Stop the live xlibrary library viewer."""

    stopped = ctx.protocol.stop_viewer("xlibrary")
    return command_response(
        ctx.raw_input,
        "Library viewer stopped." if stopped else "Library viewer is not running.",
        code="XLIBRARY_VIEWER_STOPPED",
        data={"stopped": stopped},
    )


def _required_dump_path(ctx: CommandContext, command: str) -> Path | None:
    """Read the mandatory destination path from one agent-dump command."""

    raw_path = ctx.argument.strip()
    if (
        len(raw_path) >= 2
        and raw_path[0] in {'"', "'"}
        and raw_path[-1] == raw_path[0]
    ):
        raw_path = raw_path[1:-1].strip()
    if not raw_path:
        return None
    return Path(raw_path)


def _cmd_agent_dump_context(ctx: CommandContext) -> InterfaceResponse:
    """Dump every session agent's canonical context to an explicit path."""

    destination = _required_dump_path(ctx, "agent.dump_context")
    if destination is None:
        return error_response(
            ctx.raw_input,
            "/agent.dump_context requires a path: /agent.dump_context <path>.",
            code="INVALID_ARGUMENT",
            kind="internal_command",
        )
    written_path = ctx.protocol.dump_context(destination)
    return command_response(
        ctx.raw_input,
        f"Canonical context dumped to: {written_path}",
        code="CONTEXT_DUMPED",
        data={"path": str(written_path), "session_id": ctx.protocol.session_id},
    )


def _cmd_agent_dump_model_context(ctx: CommandContext) -> InterfaceResponse:
    """Dump the provider-facing request payloads to an explicit path."""

    destination = _required_dump_path(ctx, "agent.dump_model_context")
    if destination is None:
        return error_response(
            ctx.raw_input,
            "/agent.dump_model_context requires a path: "
            "/agent.dump_model_context <path>.",
            code="INVALID_ARGUMENT",
            kind="internal_command",
        )
    written_path = ctx.protocol.dump_model_context(destination)
    return command_response(
        ctx.raw_input,
        f"Model-facing context dumped to: {written_path}",
        code="MODEL_CONTEXT_DUMPED",
        data={"path": str(written_path), "session_id": ctx.protocol.session_id},
    )


def _cmd_debug_dump_topic_context(ctx: CommandContext) -> InterfaceResponse:
    """Dump the active session's topic frame and stored graph to JSON."""

    destination = (
        _required_dump_path(ctx, "debug.dump_topic_context")
        or Path.cwd() / DEFAULT_TOPIC_CONTEXT_DUMP
    )
    written_path = ctx.protocol.dump_topic_context(destination)
    return command_response(
        ctx.raw_input,
        f"Topic context dumped to: {written_path}",
        code="TOPIC_CONTEXT_DUMPED",
        data={"path": str(written_path), "session_id": ctx.protocol.session_id},
    )


def _cmd_debug_history_dump(ctx: CommandContext) -> InterfaceResponse:
    """Dump the frontend conversation panel's plain-text history."""

    raw_path = ctx.argument.strip()
    if (
        len(raw_path) >= 2
        and raw_path[0] in {'"', "'"}
        and raw_path[-1] == raw_path[0]
    ):
        raw_path = raw_path[1:-1]
    destination = Path(raw_path) if raw_path else Path.cwd() / "chat.txt"
    written_path = ctx.protocol.dump_history(destination)
    return command_response(
        ctx.raw_input,
        f"Conversation history dumped to: {written_path}",
        code="HISTORY_DUMPED",
        data={"path": str(written_path)},
    )


def _cmd_debug_dump(ctx: CommandContext) -> InterfaceResponse:
    """Bundle the active session, workspace config, and frontend history."""

    raw_path = ctx.argument.strip()
    if (
        len(raw_path) >= 2
        and raw_path[0] in {'"', "'"}
        and raw_path[-1] == raw_path[0]
    ):
        raw_path = raw_path[1:-1]
    destination = Path(raw_path) if raw_path else None
    bundle = ctx.protocol.dump_debug_bundle(destination)
    written_path = str(bundle["path"])
    return command_response(
        ctx.raw_input,
        f"Debug bundle dumped to: {written_path}",
        code="DEBUG_DUMPED",
        data=bundle,
    )


def _cmd_debug_make_replay(ctx: CommandContext) -> InterfaceResponse:
    """Convert the active durable session into a mock replay artifact."""

    test_name = ctx.argument.strip()
    if (
        len(test_name) >= 2
        and test_name[0] in {'"', "'"}
        and test_name[-1] == test_name[0]
    ):
        test_name = test_name[1:-1]
    if not test_name:
        raise InterfaceError("Usage: /debug.make_replay <test_name>")
    replay = ctx.protocol.make_replay(test_name)
    return command_response(
        ctx.raw_input,
        f"Replay created at: {replay['path']}",
        code="REPLAY_CREATED",
        data=replay,
    )


def _cmd_exit(ctx: CommandContext) -> InterfaceResponse:
    """Ask the frontend to quit."""

    return command_response(ctx.raw_input, "", directive="quit")


def _cmd_clear(ctx: CommandContext) -> InterfaceResponse:
    """Ask the frontend to clear the screen."""

    return command_response(ctx.raw_input, "", directive="clear")
