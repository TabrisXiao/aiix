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

import json
from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any

from aiix.domain.protocol import new_message_id
from aiix.orchestration.event_bus import RenderNotice
from aiix.orchestration.event_contract import (
    Event,
    EventType,
    RunResponse,
    Source,
    SubagentCompleted,
    SubagentFailed,
    SubagentStarted,
    ToolCallRequested,
    ToolCompleted,
    ToolFailed,
)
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
    parse_tool_call_arguments,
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


def _format_command_tool_call(record: dict[str, Any]) -> str:
    """Reconstruct a readable direct-tool command from durable arguments."""

    tool_name = str(record.get("tool_name") or "unknown")
    arguments = record.get("arguments")
    if not isinstance(arguments, dict) or not arguments:
        return f"/core.tool_call.{tool_name}"
    rendered = [
        json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str)
        for value in arguments.values()
    ]
    return f"/core.tool_call.{tool_name} " + " ".join(rendered)


def _command_tool_call_response(
    command: str,
    record: dict[str, Any],
) -> InterfaceResponse | None:
    """Recreate the structured interface response for one persisted direct call."""

    result = record.get("result")
    status = str(record.get("status") or "")
    tool_name = str(record.get("tool_name") or "unknown")
    if isinstance(result, dict):
        if status == "failed" or not bool(result.get("success", True)):
            return error_response(
                command,
                str(result.get("error") or f"Tool call failed: {tool_name}"),
                code="TOOL_CALL_FAILED",
                kind="internal_command",
                data=record,
            )
        return command_response(
            command,
            json.dumps(result, indent=2, ensure_ascii=False, default=str),
            code="TOOL_CALL_COMPLETED",
            data=record,
        )
    if status in {"interrupted", "failed"}:
        return error_response(
            command,
            f"Tool call {status}: {tool_name}",
            code="TOOL_CALL_FAILED",
            kind="internal_command",
            data=record,
        )
    return None


def _stored_tool_result(content: object) -> dict[str, Any]:
    """Decode one persisted tool result without letting bad history break replay."""

    if not isinstance(content, str):
        return {"success": False, "error": "Invalid persisted tool result."}
    try:
        result = json.loads(content)
    except (TypeError, ValueError):
        return {"success": False, "error": content or "Invalid persisted tool result."}
    if not isinstance(result, dict):
        return {"success": False, "error": "Invalid persisted tool result."}
    return result


def _first_agent_user_message(agent: dict[str, Any]) -> str | None:
    """Return the delegated task text stored as the child agent's first user turn."""

    messages = agent.get("messages")
    if not isinstance(messages, list):
        return None
    for message in messages:
        if isinstance(message, dict) and message.get("role") == "user":
            content = str(message.get("content") or "")
            return content or None
    return None


def _agent_tool_call_count(agent: dict[str, Any]) -> int:
    """Count persisted model-originated tool calls for replay metadata."""

    messages = agent.get("messages")
    if not isinstance(messages, list):
        return 0
    return sum(
        len(tool_calls)
        for message in messages
        if isinstance(message, dict)
        for tool_calls in [message.get("tool_calls")]
        if isinstance(tool_calls, list)
    )


def _subagent_parent_tool_calls(
    agents: dict[str, Any],
) -> dict[str, str]:
    """Map spawned agents to the persisted call or command that created them."""

    parent_calls: dict[str, str] = {}
    for agent_id, raw_agent in agents.items():
        if not isinstance(raw_agent, dict):
            continue
        metadata = raw_agent.get("metadata")
        created_by = metadata.get("created_by") if isinstance(metadata, dict) else None
        if isinstance(created_by, dict):
            command_call_id = created_by.get("command_call_id")
            if isinstance(command_call_id, str) and command_call_id:
                parent_calls[str(agent_id)] = command_call_id

    for raw_agent in agents.values():
        if not isinstance(raw_agent, dict):
            continue
        messages = raw_agent.get("messages")
        if not isinstance(messages, list):
            continue
        for message in messages:
            if not isinstance(message, dict) or message.get("role") != "tool":
                continue
            result = _stored_tool_result(message.get("content"))
            output = result.get("output")
            child_id = output.get("agent_id") if isinstance(output, dict) else None
            if not isinstance(child_id, str) or not child_id:
                continue
            raw_sys = message.get("sys")
            parent_id = raw_sys.get("parent_id") if isinstance(raw_sys, dict) else None
            if isinstance(parent_id, str) and parent_id:
                parent_calls.setdefault(child_id, parent_id)
    return parent_calls


TerminalRunner = Callable[..., InterfaceResponse]
ConfirmationHandler = Callable[[], InterfaceResponse]
HistoryProvider = Callable[[], str]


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
        history_provider: HistoryProvider | None = None,
    ) -> None:
        """Compose parsing, commands, local execution, and backend dispatch."""

        self._client = client
        self._parser = parser or InterfaceInputParser()
        self._commands = commands or build_default_registry()
        self._terminal_runner = terminal_runner
        self._history_provider = history_provider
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

    def replay_session(self, restored: dict[str, Any]) -> list[Event | RenderNotice]:
        """Convert durable session state into ordinary interface output items.

        Frontends render these through the same paths used for live input,
        backend events, and command responses. The protocol owns reconstruction
        and chronology; presentation remains entirely frontend-owned.
        """

        timeline: list[tuple[str, int, Event | RenderNotice]] = []
        sequence = 0
        session_id = str(restored.get("session_id") or "") or None

        messages = restored.get("messages")
        if isinstance(messages, list):
            for message in messages:
                if not isinstance(message, dict):
                    continue
                role = str(message.get("role") or "")
                content = str(message.get("content") or "")
                if role == "user":
                    item: Event | RenderNotice = RenderNotice(
                        kind="input",
                        payload={"role": "user", "content": content},
                    )
                elif role == "assistant":
                    item = Event(
                        type=EventType.RUN_RESPONSE,
                        source=Source.AGENT_RUNTIME,
                        payload=RunResponse(content=content),
                        session_id=session_id,
                    )
                else:
                    continue
                timeline.append(
                    (str(message.get("created_at") or ""), sequence, item)
                )
                sequence += 1

        command_tool_calls = restored.get("command_tool_calls")
        if isinstance(command_tool_calls, list):
            for record in command_tool_calls:
                if not isinstance(record, dict):
                    continue
                command = _format_command_tool_call(record)
                requested_at = str(record.get("requested_at") or "")
                timeline.append(
                    (
                        requested_at,
                        sequence,
                        RenderNotice(
                            kind="input",
                            payload={"role": "user", "content": command},
                        ),
                    )
                )
                sequence += 1
                response = _command_tool_call_response(command, record)
                if response is not None:
                    timeline.append(
                        (
                            str(record.get("completed_at") or requested_at),
                            sequence,
                            RenderNotice(kind="response", payload=response.to_dict()),
                        )
                    )
                    sequence += 1

        sequence = self._append_agent_replay_items(
            restored,
            timeline,
            sequence,
            session_id,
        )

        runs = restored.get("runs")
        if isinstance(runs, list):
            for run in runs:
                if not isinstance(run, dict):
                    continue
                status = str(run.get("status") or "")
                timestamp = str(
                    run.get("finished_at") or run.get("started_at") or ""
                )
                if status == "interrupted":
                    item = Event(
                        type=EventType.RUN_RESPONSE,
                        source=Source.ORCHESTRATOR,
                        payload=RunResponse(content="", mode="interrupted"),
                        session_id=session_id,
                        run_id=str(run.get("run_id") or "") or None,
                    )
                elif status == "failed":
                    item = RenderNotice(kind="system", payload="run failed")
                else:
                    continue
                timeline.append((timestamp, sequence, item))
                sequence += 1

        return [item for _timestamp, _sequence, item in sorted(timeline)]

    def _append_agent_replay_items(
        self,
        restored: dict[str, Any],
        timeline: list[tuple[str, int, Event | RenderNotice]],
        sequence: int,
        session_id: str | None,
    ) -> int:
        """Append persisted delegation and tool lifecycle events to a replay."""

        agents = restored.get("agents")
        if not isinstance(agents, dict):
            return sequence
        main_agent_id = str(restored.get("main_agent_id") or "")
        parent_tool_calls = _subagent_parent_tool_calls(agents)

        for agent_id, raw_agent in agents.items():
            if not isinstance(raw_agent, dict):
                continue
            resolved_agent_id = str(agent_id)
            raw_runs = raw_agent.get("runs")
            runs = (
                [run for run in raw_runs if isinstance(run, dict)]
                if isinstance(raw_runs, list)
                else []
            )
            run = runs[-1] if runs else {}
            run_id = str(run.get("run_id") or "") or None
            source = (
                Source.AGENT_RUNTIME
                if resolved_agent_id == main_agent_id
                else Source.SUBAGENT
            )

            if resolved_agent_id != main_agent_id:
                parent_tool_call_id = parent_tool_calls.get(resolved_agent_id, "")
                task = _first_agent_user_message(raw_agent)
                timeline.append(
                    (
                        str(raw_agent.get("created_at") or ""),
                        sequence,
                        Event(
                            type=EventType.SUBAGENT_STARTED,
                            source=Source.SUBAGENT,
                            payload=SubagentStarted(
                                subagent_type=str(
                                    raw_agent.get("agent_type") or "subagent"
                                ),
                                subagent_agent_id=resolved_agent_id,
                                parent_run_id="",
                                parent_tool_call_id=parent_tool_call_id,
                                task_name=(
                                    str(raw_agent["task_name"])
                                    if raw_agent.get("task_name") is not None
                                    else None
                                ),
                                task=task,
                            ),
                            session_id=session_id,
                            run_id=run_id,
                        ),
                    )
                )
                sequence += 1

            raw_messages = raw_agent.get("messages")
            if isinstance(raw_messages, list):
                for message in raw_messages:
                    if not isinstance(message, dict):
                        continue
                    created_at = str(message.get("created_at") or "")
                    tool_calls = message.get("tool_calls")
                    if isinstance(tool_calls, list):
                        for tool_call in tool_calls:
                            if not isinstance(tool_call, dict):
                                continue
                            raw_sys = tool_call.get("sys")
                            tool_call_id = (
                                str(raw_sys.get("info_id") or "")
                                if isinstance(raw_sys, dict)
                                else ""
                            )
                            arguments = tool_call.get("arguments")
                            timeline.append(
                                (
                                    created_at,
                                    sequence,
                                    Event(
                                        type=EventType.TOOL_CALL_REQUESTED,
                                        source=source,
                                        payload=ToolCallRequested(
                                            tool_call_id=tool_call_id,
                                            tool_name=str(
                                                tool_call.get("name") or "tool"
                                            ),
                                            arguments=(
                                                dict(arguments)
                                                if isinstance(arguments, dict)
                                                else {}
                                            ),
                                            agent_message=(
                                                str(message.get("content") or "")
                                                or None
                                            ),
                                            agent_id=resolved_agent_id,
                                        ),
                                        session_id=session_id,
                                        run_id=run_id,
                                    ),
                                )
                            )
                            sequence += 1
                    if str(message.get("role") or "") != "tool":
                        continue
                    result = _stored_tool_result(message.get("content"))
                    raw_sys = message.get("sys")
                    tool_call_id = (
                        str(raw_sys.get("parent_id") or "")
                        if isinstance(raw_sys, dict)
                        else ""
                    )
                    tool_name = str(message.get("name") or "tool")
                    if bool(result.get("success")):
                        event_type = EventType.TOOL_COMPLETED
                        payload = ToolCompleted(
                            tool_call_id=tool_call_id,
                            tool_name=tool_name,
                            return_code=(
                                int(result["return_code"])
                                if isinstance(result.get("return_code"), int)
                                else None
                            ),
                            agent_id=resolved_agent_id,
                        )
                    else:
                        event_type = EventType.TOOL_FAILED
                        payload = ToolFailed(
                            tool_call_id=tool_call_id,
                            tool_name=tool_name,
                            error=str(
                                result.get("error") or "Unknown tool failure."
                            ),
                            agent_id=resolved_agent_id,
                        )
                    timeline.append(
                        (
                            created_at,
                            sequence,
                            Event(
                                type=event_type,
                                source=source,
                                payload=payload,
                                session_id=session_id,
                                run_id=run_id,
                            ),
                        )
                    )
                    sequence += 1

            if resolved_agent_id == main_agent_id:
                continue
            status = str(run.get("status") or "")
            finished_at = str(
                run.get("finished_at")
                or raw_agent.get("updated_at")
                or raw_agent.get("created_at")
                or ""
            )
            subagent_type = str(raw_agent.get("agent_type") or "subagent")
            parent_tool_call_id = parent_tool_calls.get(resolved_agent_id, "")
            if status == "completed":
                event_type = EventType.SUBAGENT_COMPLETED
                payload = SubagentCompleted(
                    subagent_type=subagent_type,
                    subagent_agent_id=resolved_agent_id,
                    parent_run_id="",
                    parent_tool_call_id=parent_tool_call_id,
                    tool_calls=_agent_tool_call_count(raw_agent),
                )
            else:
                event_type = EventType.SUBAGENT_FAILED
                payload = SubagentFailed(
                    subagent_type=subagent_type,
                    subagent_agent_id=resolved_agent_id,
                    parent_run_id="",
                    parent_tool_call_id=parent_tool_call_id,
                    error=f"Persisted subagent run status: {status or 'unknown'}.",
                )
            timeline.append(
                (
                    finished_at,
                    sequence,
                    Event(
                        type=event_type,
                        source=Source.SUBAGENT,
                        payload=payload,
                        session_id=session_id,
                        run_id=run_id,
                    ),
                )
            )
            sequence += 1
        return sequence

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

    def available_tool_calls(self) -> dict[str, object]:
        """Return the complete direct core tool-call surface."""

        return self._client.list_tool_calls()

    def call_tool(
        self,
        tool_name: str,
        arguments: dict[str, object],
    ) -> dict[str, object]:
        """Execute one direct tool call without creating an agent turn."""

        return self._client.call_tool(tool_name, arguments)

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
        """Write every current session agent's canonical context to JSON."""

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

    def dump_history(self, destination: Path) -> Path:
        """Write the frontend's plain conversation-panel history to a text file."""

        if self._history_provider is None:
            raise InterfaceError(
                "Conversation history dumping is unavailable for this frontend."
            )
        try:
            history = self._history_provider()
            resolved_destination = destination.expanduser().resolve()
            resolved_destination.parent.mkdir(parents=True, exist_ok=True)
            resolved_destination.write_text(
                history + ("\n" if history and not history.endswith("\n") else ""),
                encoding="utf-8",
            )
            return resolved_destination
        except (OSError, RuntimeError, ValueError) as exc:
            raise InterfaceError(f"Could not dump conversation history: {exc}") from exc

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
            prefix = "core.tool_call."
            if parsed.command_name.startswith(prefix):
                tool_name = parsed.command_name[len(prefix) :]
                if tool_name:
                    return self._dispatch_core_tool_call(parsed, tool_name)
            return self._unknown_command_response(parsed)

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

    def _dispatch_core_tool_call(
        self,
        parsed: ParsedInput,
        tool_name: str,
    ) -> InterfaceResponse:
        """Resolve, parse, and directly execute one agent-provided tool."""

        try:
            description = self.available_tool_calls()
        except InterfaceError as exc:
            return error_response(
                parsed.raw_input,
                str(exc),
                code="COMMAND_FAILED",
                kind="internal_command",
            )
        raw_tools = description.get("tools", [])
        tools = {
            str(tool.get("name", "")): tool
            for tool in raw_tools
            if isinstance(tool, dict)
        }
        tool = tools.get(tool_name)
        if tool is None:
            return self._unknown_command_response(parsed)
        raw_schema = tool.get("input_schema", {})
        input_schema = dict(raw_schema) if isinstance(raw_schema, dict) else {}
        try:
            arguments = parse_tool_call_arguments(parsed.argument, input_schema)
        except ValueError as exc:
            return error_response(
                parsed.raw_input,
                str(exc),
                code="INVALID_ARGUMENT",
                kind="internal_command",
            )
        try:
            data = self.call_tool(tool_name, arguments)
        except InterfaceError as exc:
            return error_response(
                parsed.raw_input,
                str(exc),
                code="COMMAND_FAILED",
                kind="internal_command",
            )
        raw_result = data.get("result", {})
        result = raw_result if isinstance(raw_result, dict) else {}
        result_text = json.dumps(result, indent=2, ensure_ascii=False)
        if bool(result.get("success")):
            return command_response(
                parsed.raw_input,
                result_text,
                code="TOOL_CALL_COMPLETED",
                data=data,
            )
        return error_response(
            parsed.raw_input,
            str(result.get("error") or f"Tool call failed: {tool_name}"),
            code="TOOL_CALL_FAILED",
            kind="internal_command",
            data=data,
        )

    @staticmethod
    def _unknown_command_response(parsed: ParsedInput) -> InterfaceResponse:
        """Return the standard unknown-command response for dynamic misses."""

        return error_response(
            parsed.raw_input,
            f"Unknown command: /{parsed.command_name}. Type /help for a list.",
            code="UNKNOWN_COMMAND",
        )
