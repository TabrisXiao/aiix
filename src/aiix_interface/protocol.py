"""Frontend-neutral language protocol for aiix interfaces.

`InterfaceProtocol` owns the user-facing language understood by every frontend:

- plain text becomes a typed backend run request through `GatewayClient`
- `/commands` are resolved through the shared command registry
- `!commands` execute in the local shell
- `//` and `!!` escape the command prefixes

The protocol contains no presentation code. CLI and TUI frontends feed it text,
render the returned/emitted `InterfaceResponse`, and honor optional directives
such as `quit`, `clear`, or `interact`.
"""

from __future__ import annotations

import json
import os
import tempfile
import webbrowser
from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any

from aiix.domain.protocol import new_message_id
from aiix_interface.inbox import RenderNotice
from aiix.orchestration.event_contract import (
    AgentMessage,
    RunResponse,
    ShellJobCompleted,
    ShellJobStarted,
    Source,
    SubagentCompleted,
    SubagentFailed,
    SubagentStarted,
    SubagentIterationLimit,
    SubagentYielded,
    ToolCallRequested,
    ToolCompleted,
    ToolFailed,
    build_workflow_package,
)
from aiix.orchestration.ports import InterfaceEndpoint, PortPackage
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
from aiix_interface.viewers import (
    CONTEXT_PAGE,
    MEMORY_PAGE,
    ContextSnapshotSource,
    XLIBRARY_PAGE,
    LoopbackViewer,
    MemorySnapshotSource,
    XlibrarySnapshotSource,
)
from aiix_interface.gateway_client import GatewayClient, InterfaceError
from aiix_interface.interaction import confirmation_interaction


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


def _stored_shell_job_completion(content: object) -> tuple[str, str] | None:
    """Decode the durable background notice used to reconstruct job UI state."""

    prefix = "Detached shell job completion:\n"
    if not isinstance(content, str) or not content.startswith(prefix):
        return None
    try:
        payload = json.loads(content[len(prefix) :])
    except (TypeError, ValueError):
        return None
    if not isinstance(payload, dict) or payload.get("event") != (
        "detached_shell_job_completed"
    ):
        return None
    signature = str(payload.get("signature") or "")
    status = str(payload.get("status") or "unknown")
    return (signature, status) if signature else None


def _first_agent_user_message(agent: dict[str, Any]) -> str | None:
    """Return the delegated task text stored as the child agent's first user turn."""

    messages = agent.get("messages")
    if not isinstance(messages, list):
        return None
    for message in messages:
        if (
            isinstance(message, dict)
            and message.get("role") == "user"
            and message.get("origin") == "user"
        ):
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


def _agent_has_final_response(agent: dict[str, Any]) -> bool:
    """Return whether a persisted delegated transcript reached a final answer."""

    messages = agent.get("messages")
    if not isinstance(messages, list):
        return False
    return any(
        isinstance(message, dict)
        and message.get("role") == "agent"
        and message.get("origin") == "agent"
        and not message.get("tool_calls")
        for message in messages
    )


def _agent_turn_status(agent: dict[str, Any]) -> str | None:
    """Return the durable summary outcome for an agent's latest turn."""

    metadata = agent.get("metadata")
    conversation = (
        metadata.get("conversation_status") if isinstance(metadata, dict) else None
    )
    status = (
        conversation.get("last_turn_status")
        if isinstance(conversation, dict)
        else None
    )
    return str(status) if isinstance(status, str) and status else None


def _agent_yield_details(agent: dict[str, Any]) -> tuple[str, tuple[str, ...]]:
    """Return the last committed explicit handoff from a delegated transcript."""

    messages = agent.get("messages")
    if not isinstance(messages, list):
        return "Subagent yielded to its parent.", ()
    for message in reversed(messages):
        if (
            not isinstance(message, dict)
            or message.get("kind") != "tool_result"
            or message.get("name") != "yield_control"
        ):
            continue
        result = _stored_tool_result(message.get("content"))
        output = result.get("output")
        if not isinstance(output, dict):
            break
        summary = str(output.get("summary") or "Subagent yielded to its parent.")
        raw_signatures = output.get("handoff_job_signatures")
        signatures = (
            tuple(str(item) for item in raw_signatures if isinstance(item, str))
            if isinstance(raw_signatures, list)
            else ()
        )
        return summary, signatures
    return "Subagent yielded to its parent.", ()


def _subagent_parent_tool_signatures(
    agents: dict[str, Any],
) -> dict[str, str]:
    """Map spawned agents to the persisted tool signature that created them."""

    parent_calls: dict[str, str] = {}
    for runtime_id, raw_agent in agents.items():
        if not isinstance(raw_agent, dict):
            continue
        metadata = raw_agent.get("metadata")
        created_by = metadata.get("created_by") if isinstance(metadata, dict) else None
        if isinstance(created_by, dict):
            command_call_id = created_by.get("command_call_id")
            if isinstance(command_call_id, str) and command_call_id:
                parent_calls[str(runtime_id)] = command_call_id

    for raw_agent in agents.values():
        if not isinstance(raw_agent, dict):
            continue
        messages = raw_agent.get("messages")
        if not isinstance(messages, list):
            continue
        for message in messages:
            if (
                not isinstance(message, dict)
                or message.get("kind") != "tool_result"
            ):
                continue
            result = _stored_tool_result(message.get("content"))
            output = result.get("output")
            child_id = output.get("runtime_id") if isinstance(output, dict) else None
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
    # Run when the user explicitly chooses deny; leaving without an answer does not.
    on_reject: ConfirmationHandler | None = None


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
        browser_opener: Callable[[str], Any] | None = webbrowser.open,
        memory_path: Path | None = None,
    ) -> None:
        """Compose parsing, commands, local execution, and backend dispatch."""

        self._client = client
        self._parser = parser or InterfaceInputParser()
        self._commands = commands or build_default_registry()
        self._terminal_runner = terminal_runner
        self._history_provider = history_provider
        self._awaiting_model_selection = False
        self._pending_confirmations: dict[str, _PendingConfirmation] = {}
        self._browser_opener = browser_opener
        # The memory file the frontend loaded with `--load_memory`; `None` is the
        # workspace's own `memory.json`, exactly as for the orchestrator.
        self._memory_path = memory_path
        self._viewers: dict[str, LoopbackViewer] = {}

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
    def conversation_status(self) -> dict[str, Any]:
        """Return the main agent's latest conversation status."""

        return self._client.conversation_status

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
        """Apply shared presentation policy to one inbox item.

        Tool lifecycle events remain visible so frontends can report running,
        finished, and failed calls. Only the high-volume stdout/stderr stream
        chunks are omitted when ``cli.setup.suppress_tool_output`` is enabled.
        Frontend-local terminal commands are unaffected because their captured
        output is an ``InterfaceResponse``, not a backend tool stream.
        """

        if (
            self.config.suppress_tool_output
            and isinstance(item, PortPackage)
            and item.data_type is InterfaceEndpoint.PortDataType.STREAM_CHUNK
        ):
            return None
        return item

    def replay_session(
        self,
        restored: dict[str, Any],
    ) -> list[PortPackage | RenderNotice]:
        """Convert durable session state into ordinary interface output items.

        Frontends render these through the same paths used for live input,
        backend events, and command responses. The protocol owns reconstruction
        and chronology; presentation remains entirely frontend-owned.
        """

        timeline: list[tuple[str, int, PortPackage | RenderNotice]] = []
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
                    item: PortPackage | RenderNotice = RenderNotice(
                        kind="input",
                        payload={"role": "user", "content": content},
                    )
                elif role == "assistant":
                    item = build_workflow_package(
                        InterfaceEndpoint.PortDataType.RUN_RESPONSE,
                        RunResponse(content=content),
                        source=Source.AGENT_RUNTIME,
                        session_id=session_id,
                        final=True,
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
        agents = restored.get("agents")
        main_runtime_id = str(restored.get("main_runtime_id") or "")
        main_agent = agents.get(main_runtime_id) if isinstance(agents, dict) else None
        if isinstance(main_agent, dict):
            status = _agent_turn_status(main_agent)
            timestamp = str(main_agent.get("updated_at") or "")
            if status == "interrupted":
                timeline.append(
                    (
                        timestamp,
                        sequence,
                        build_workflow_package(
                            InterfaceEndpoint.PortDataType.RUN_RESPONSE,
                            RunResponse(content="", mode="interrupted"),
                            source=Source.ORCHESTRATOR,
                            session_id=session_id,
                            final=True,
                        ),
                    )
                )
            elif status == "failed":
                timeline.append(
                    (timestamp, sequence, RenderNotice(kind="system", payload="run failed"))
                )

        return [item for _timestamp, _sequence, item in sorted(timeline)]

    def _append_agent_replay_items(
        self,
        restored: dict[str, Any],
        timeline: list[tuple[str, int, PortPackage | RenderNotice]],
        sequence: int,
        session_id: str | None,
    ) -> int:
        """Append persisted delegation and tool lifecycle events to a replay."""

        agents = restored.get("agents")
        if not isinstance(agents, dict):
            return sequence
        main_runtime_id = str(restored.get("main_runtime_id") or "")
        parent_tool_signatures = _subagent_parent_tool_signatures(agents)

        for runtime_id, raw_agent in agents.items():
            if not isinstance(raw_agent, dict):
                continue
            resolved_runtime_id = str(runtime_id)
            source = (
                Source.AGENT_RUNTIME
                if resolved_runtime_id == main_runtime_id
                else Source.SUBAGENT
            )

            if resolved_runtime_id != main_runtime_id:
                parent_tool_signature = parent_tool_signatures.get(resolved_runtime_id, "")
                task = _first_agent_user_message(raw_agent)
                timeline.append(
                    (
                        str(raw_agent.get("created_at") or ""),
                        sequence,
                        build_workflow_package(
                            InterfaceEndpoint.PortDataType.SUBAGENT_STARTED,
                            SubagentStarted(
                                subagent_area=str(
                                    raw_agent.get("area") or "subagent"
                                ),
                                subagent_runtime_id=resolved_runtime_id,
                                parent_signature="",
                                parent_tool_signature=parent_tool_signature,
                                task_name=(
                                    str(raw_agent["task_name"])
                                    if raw_agent.get("task_name") is not None
                                    else None
                                ),
                                task=task,
                            ),
                            source=Source.SUBAGENT,
                            session_id=session_id,
                            final=False,
                        ),
                    )
                )
                sequence += 1

            raw_messages = raw_agent.get("messages")
            if isinstance(raw_messages, list):
                tool_arguments_by_signature: dict[str, dict[str, Any]] = {}
                for message in raw_messages:
                    if not isinstance(message, dict):
                        continue
                    created_at = str(message.get("created_at") or "")
                    tool_calls = message.get("tool_calls")
                    if isinstance(tool_calls, list):
                        message_content = str(message.get("content") or "")
                        if (
                            str(message.get("role") or "") == "agent"
                            and message_content
                            and tool_calls
                        ):
                            raw_message_sys = message.get("sys")
                            info_id = (
                                str(raw_message_sys.get("info_id") or "")
                                if isinstance(raw_message_sys, dict)
                                else ""
                            )
                            timeline.append(
                                (
                                    created_at,
                                    sequence,
                                    build_workflow_package(
                                        InterfaceEndpoint.PortDataType.AGENT_MESSAGE,
                                        AgentMessage(
                                            info_id=info_id,
                                            content=message_content,
                                            runtime_id=resolved_runtime_id,
                                        ),
                                        source=source,
                                        session_id=session_id,
                                        final=False,
                                    ),
                                )
                            )
                            sequence += 1
                        for tool_call in tool_calls:
                            if not isinstance(tool_call, dict):
                                continue
                            raw_sys = tool_call.get("sys")
                            tool_signature = (
                                str(raw_sys.get("info_id") or "")
                                if isinstance(raw_sys, dict)
                                else ""
                            )
                            arguments = tool_call.get("arguments")
                            if tool_signature and isinstance(arguments, dict):
                                tool_arguments_by_signature[tool_signature] = dict(
                                    arguments
                                )
                            timeline.append(
                                (
                                    created_at,
                                    sequence,
                                    build_workflow_package(
                                        InterfaceEndpoint.PortDataType.TOOL_CALL_REQUESTED,
                                        ToolCallRequested(
                                            signature=tool_signature,
                                            tool_name=str(
                                                tool_call.get("name") or "tool"
                                            ),
                                            arguments=(
                                                dict(arguments)
                                                if isinstance(arguments, dict)
                                                else {}
                                            ),
                                            runtime_id=resolved_runtime_id,
                                        ),
                                        source=source,
                                        session_id=session_id,
                                        final=False,
                                    ),
                                )
                            )
                            sequence += 1
                    completion = _stored_shell_job_completion(message.get("content"))
                    if completion is not None:
                        job_signature, job_status = completion
                        timeline.append(
                            (
                                created_at,
                                sequence,
                                build_workflow_package(
                                    InterfaceEndpoint.PortDataType.SHELL_JOB_COMPLETED,
                                    ShellJobCompleted(
                                        signature=job_signature,
                                        status=job_status,
                                    ),
                                    source=source,
                                    session_id=session_id,
                                    final=False,
                                ),
                            )
                        )
                        sequence += 1
                        continue
                    if str(message.get("kind") or "") != "tool_result":
                        continue
                    result = _stored_tool_result(message.get("content"))
                    raw_sys = message.get("sys")
                    tool_signature = (
                        str(raw_sys.get("parent_id") or "")
                        if isinstance(raw_sys, dict)
                        else ""
                    )
                    tool_name = str(message.get("name") or "tool")
                    if bool(result.get("success")):
                        arguments = tool_arguments_by_signature.get(tool_signature, {})
                        is_detached_shell = (
                            tool_name == "shell_command"
                            and str(arguments.get("mode") or "foreground") == "job"
                        )
                        if is_detached_shell:
                            output = result.get("output")
                            job_signature = (
                                str(output.get("signature") or tool_signature)
                                if isinstance(output, dict)
                                else tool_signature
                            )
                            data_type = (
                                InterfaceEndpoint.PortDataType.SHELL_JOB_STARTED
                            )
                            payload = ShellJobStarted(signature=job_signature)
                        else:
                            data_type = InterfaceEndpoint.PortDataType.TOOL_COMPLETED
                            payload = ToolCompleted(
                                signature=tool_signature,
                                tool_name=tool_name,
                                return_code=(
                                    int(result["return_code"])
                                    if isinstance(result.get("return_code"), int)
                                    else None
                                ),
                                result_status=(
                                    str(result["output"]["status"])
                                    if isinstance(result.get("output"), dict)
                                    and isinstance(result["output"].get("status"), str)
                                    else None
                                ),
                                runtime_id=resolved_runtime_id,
                            )
                    else:
                        data_type = InterfaceEndpoint.PortDataType.TOOL_FAILED
                        payload = ToolFailed(
                            signature=tool_signature,
                            tool_name=tool_name,
                            error=str(
                                result.get("error") or "Unknown tool failure."
                            ),
                            runtime_id=resolved_runtime_id,
                        )
                    timeline.append(
                        (
                            created_at,
                            sequence,
                            build_workflow_package(
                                data_type,
                                payload,
                                source=source,
                                session_id=session_id,
                                final=False,
                            ),
                        )
                    )
                    sequence += 1

            if resolved_runtime_id == main_runtime_id:
                continue
            finished_at = str(
                raw_agent.get("updated_at") or raw_agent.get("created_at") or ""
            )
            subagent_area = str(raw_agent.get("area") or "subagent")
            parent_tool_signature = parent_tool_signatures.get(resolved_runtime_id, "")
            status = _agent_turn_status(raw_agent)
            if status == "yielded":
                summary, handoff_job_signatures = _agent_yield_details(raw_agent)
                data_type = InterfaceEndpoint.PortDataType.SUBAGENT_YIELDED
                payload = SubagentYielded(
                    subagent_area=subagent_area,
                    subagent_runtime_id=resolved_runtime_id,
                    parent_signature="",
                    parent_tool_signature=parent_tool_signature,
                    summary=summary,
                    handoff_job_signatures=handoff_job_signatures,
                    tool_calls=_agent_tool_call_count(raw_agent),
                )
            elif status == "iteration_limit":
                data_type = InterfaceEndpoint.PortDataType.SUBAGENT_ITERATION_LIMIT
                payload = SubagentIterationLimit(
                    subagent_area=subagent_area,
                    subagent_runtime_id=resolved_runtime_id,
                    parent_signature="",
                    parent_tool_signature=parent_tool_signature,
                    summary="stopped at its iteration limit",
                    tool_calls=_agent_tool_call_count(raw_agent),
                )
            elif status == "completed" or (
                status is None and _agent_has_final_response(raw_agent)
            ):
                data_type = InterfaceEndpoint.PortDataType.SUBAGENT_COMPLETED
                payload = SubagentCompleted(
                    subagent_area=subagent_area,
                    subagent_runtime_id=resolved_runtime_id,
                    parent_signature="",
                    parent_tool_signature=parent_tool_signature,
                    tool_calls=_agent_tool_call_count(raw_agent),
                )
            else:
                data_type = InterfaceEndpoint.PortDataType.SUBAGENT_FAILED
                payload = SubagentFailed(
                    subagent_area=subagent_area,
                    subagent_runtime_id=resolved_runtime_id,
                    parent_signature="",
                    parent_tool_signature=parent_tool_signature,
                    error="Persisted subagent did not produce a final response.",
                )
            timeline.append(
                (
                    finished_at,
                    sequence,
                    build_workflow_package(
                        data_type,
                        payload,
                        source=Source.SUBAGENT,
                        session_id=session_id,
                        final=False,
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

    def list_command_families(self) -> list[str]:
        """Return the first-level command names `/help` chooses between."""

        return self._commands.first_segments()

    def list_command_family(self, parent: str) -> list[InternalCommand]:
        """Return every command at or below one first-level name."""

        return self._commands.descendants(parent)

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

    def compact_context(self) -> str:
        """Ask the backend to compact the session's context now; return the signature."""

        return self._client.compact_context()

    def interrupt_run(self) -> None:
        """Forward an interrupt through the typed backend event contract."""

        self._client.interrupt_run()

    def confirm_tool(
        self,
        signature: str,
        decision: str,
        rejection_reason: str | None = None,
    ) -> str:
        """Forward a backend tool decision and its optional rejection reason."""

        return self._client.confirm_tool(signature, decision, rejection_reason)

    def list_runtimes(self) -> str:
        """Request the active session's runtime catalog."""

        return self._client.list_runtimes()

    def orchestrator_status(self) -> str:
        """Request the orchestrator's runtime and module status summary."""

        return self._client.orchestrator_status()

    def temp_status(self) -> str:
        """Request current workspace temp usage."""

        return self._client.temp_status()

    def cost_today(self) -> str:
        """Request today's organization spend from provider admin cost APIs."""

        return self._client.cost_today()

    def cleanup_temp(self) -> str:
        """Request user-confirmed cleanup of eligible inactive artifacts."""

        return self._client.cleanup_temp()

    def runtime_status(self, runtime_id: str) -> str:
        """Request one live or durable runtime status."""

        return self._client.runtime_status(runtime_id)

    def cancel_runtime(self, runtime_id: str) -> str:
        """Cancel current work on one runtime without closing a persistent host."""

        return self._client.cancel_runtime(runtime_id)

    def instruct_runtime(self, runtime_id: str, content: str) -> str:
        """Send one instruction to a runtime safe-checkpoint mailbox."""

        return self._client.instruct_runtime(runtime_id, content)

    def subscribe_runtime(self, runtime_id: str | None, *, enabled: bool) -> str:
        """Change runtime lifecycle projection subscriptions."""

        return self._client.subscribe_runtime(runtime_id, enabled=enabled)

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
        on_reject: ConfirmationHandler | None = None,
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
            on_reject=on_reject,
        )
        interaction = dict(details or {})
        interaction.update(
            confirmation_interaction(
                confirmation_id,
                prompt,
                include_other=False,
            ).to_dict()
        )
        interaction["action"] = action
        return command_response(
            raw_input,
            prompt,
            code="CONFIRMATION_REQUIRED",
            data={"interaction": interaction},
            directive="interact",
        )

    def resolve_confirmation(
        self,
        confirmation_id: str,
        accepted: bool,
        *,
        answered: bool = True,
    ) -> InterfaceResponse:
        """Resolve a pending command continuation and emit its final response.

        `answered=False` means the frontend gave up without a choice (end of input,
        Ctrl+C). That cancels like a deny but never runs a deny action.
        """

        pending = self._pending_confirmations.pop(confirmation_id, None)
        if pending is None:
            response = error_response(
                "",
                "The confirmation request is no longer available.",
                code="UNKNOWN_CONFIRMATION",
                kind="internal_command",
            )
        elif not accepted and answered and pending.on_reject is not None:
            try:
                response = pending.on_reject()
            except InterfaceError as exc:
                response = error_response(
                    pending.raw_input,
                    str(exc),
                    code="COMMAND_FAILED",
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

    def job_recovery_prompt(self) -> InterfaceResponse | None:
        """Ask whether to recover the unfinished jobs an earlier run left, if any.

        Approve reattaches or settles them; deny stops and deletes them. A frontend
        that closes without an answer leaves them for the next start.
        """

        count = self._client.pending_job_recovery
        if count <= 0:
            return None
        noun = "job" if count == 1 else "jobs"
        prompt = (
            f"{count} background shell {noun} from an earlier AIIX run did not "
            "finish. Recover them? Approve reattaches running jobs and settles the "
            "rest; deny stops them and deletes their files."
        )

        def send(decision: str) -> InterfaceResponse:
            signature = self._client.recover_shell_jobs(decision)
            return command_response(
                "/jobs.recover",
                "Recovering background jobs."
                if decision == "recover"
                else "Discarding background jobs.",
                code="JOB_RECOVERY_REQUESTED",
                data={"signature": signature, "decision": decision},
            )

        return self.request_confirmation(
            raw_input="/jobs.recover",
            prompt=prompt,
            action="recover background jobs",
            on_confirm=lambda: send("recover"),
            on_reject=lambda: send("discard"),
            details={"pending_jobs": count},
        )

    def reinitialize_workspace(self) -> dict[str, Any]:
        """Reset the shared workspace configuration."""

        return self._client.reinitialize_workspace()

    def dump_context(self, destination: Path) -> Path:
        """Write every current session agent's canonical context to JSON.

        For a session running the topic context engine the main agent's context is
        the *active topic's* thread plus its frame blocks, which is what the engine
        would assemble — not the flat transcript behind it.
        """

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

    def show_context_viewer(self) -> dict[str, Any]:
        """Start (or reuse) the live context viewer and open it in a browser.

        The viewer follows whichever session is active when the page polls, so it
        starts even before a session exists and fills in once one does.
        """

        return self._show_viewer(
            "context",
            lambda: LoopbackViewer(
                ContextSnapshotSource(self.config.workspace, lambda: self.session_id),
                CONTEXT_PAGE,
            ),
        )

    def show_memory_viewer(self) -> dict[str, Any]:
        """Start (or reuse) the live memory-file viewer and open it in a browser."""

        return self._show_viewer(
            "memory",
            lambda: LoopbackViewer(
                MemorySnapshotSource(self.config.workspace, self._memory_path),
                MEMORY_PAGE,
            ),
        )

    def show_xlibrary_viewer(self) -> dict[str, Any]:
        """Start (or reuse) the live xlibrary library viewer and open it in a browser."""

        return self._show_viewer(
            "xlibrary",
            lambda: LoopbackViewer(XlibrarySnapshotSource(self.config.workspace), XLIBRARY_PAGE),
        )

    def stop_viewer(self, name: str) -> bool:
        """Stop one live viewer (`context`, `memory`, or `xlibrary`); return whether it ran."""

        viewer = self._viewers.get(name)
        return viewer.stop() if viewer is not None else False

    def stop_viewers(self) -> None:
        """Stop every live viewer this frontend started."""

        for viewer in self._viewers.values():
            viewer.stop()

    def _show_viewer(
        self, name: str, create: Callable[[], LoopbackViewer]
    ) -> dict[str, Any]:
        viewer = self._viewers.get(name)
        if viewer is None:
            viewer = self._viewers[name] = create()
        try:
            url, started = viewer.start()
        except OSError as exc:
            raise InterfaceError(f"Could not start the {name} viewer: {exc}") from exc
        opened = False
        if self._browser_opener is not None:
            try:
                opened = bool(self._browser_opener(url))
            except Exception:  # noqa: BLE001 - the URL is still printed
                opened = False
        return {"url": url, "started": started, "opened": opened}

    def dump_model_context(self, destination: Path) -> Path:
        """Write the provider request body each agent's next inference would send.

        One step past `dump_context`: the canonical record is translated by the
        adapter its own model selects, so the file holds the JSON the API would
        receive. Nothing is sent and no credential is needed.
        """

        if not self.session_id:
            raise InterfaceError("No active session exists.")
        try:
            from aiix.inference_context import dump_session_model_context

            return dump_session_model_context(
                self.config.workspace,
                self.session_id,
                destination,
            )
        except (OSError, RuntimeError, ValueError) as exc:
            raise InterfaceError(
                f"Could not dump the model-facing context: {exc}"
            ) from exc

    def dump_topic_context(self, destination: Path) -> Path:
        """Write the session's topic frame and the stored graph behind it.

        Only meaningful under the topic context engine; a session on any other
        engine reports that and writes nothing.
        """

        if not self.session_id:
            raise InterfaceError("No active session exists.")
        try:
            from aiix.inference_context import dump_session_topic_context

            return dump_session_topic_context(
                self.config.workspace,
                self.session_id,
                destination,
            )
        except (OSError, RuntimeError, ValueError) as exc:
            raise InterfaceError(f"Could not dump the topic context: {exc}") from exc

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

    def set_history_provider(self, provider: HistoryProvider | None) -> None:
        """Attach or replace the frontend's thread-safe history snapshot source."""

        self._history_provider = provider

    def dump_debug_bundle(self, destination: Path | None = None) -> dict[str, Any]:
        """Snapshot the active session, config, and visible chat into one folder."""

        if not self.session_id:
            raise InterfaceError("No active session exists.")
        if self._history_provider is None:
            raise InterfaceError(
                "Conversation history dumping is unavailable for this frontend."
            )

        session_path = (
            self.config.sessions_dir / self.session_id / "session.json"
        )
        config_path = self.config.config_path
        try:
            session_bytes = session_path.read_bytes()
            config_bytes = config_path.read_bytes()
            session_payload = json.loads(session_bytes.decode("utf-8"))
            if not isinstance(session_payload, dict):
                raise ValueError("the session JSON root is not an object")
            history = self._history_provider()
            history_bytes = (
                history + ("\n" if history and not history.endswith("\n") else "")
            ).encode("utf-8")

            if destination is None:
                destination = Path.cwd() / self.session_id
            resolved_destination = destination.expanduser().resolve()
            if resolved_destination.exists() and not resolved_destination.is_dir():
                raise ValueError(
                    f"debug bundle destination is not a folder: {resolved_destination}"
                )
            resolved_destination.mkdir(parents=True, exist_ok=True)

            outputs = {
                "session": resolved_destination / session_path.name,
                "config": resolved_destination / config_path.name,
                "history": resolved_destination / "chat.txt",
            }
            self._write_snapshot(outputs["session"], session_bytes)
            self._write_snapshot(outputs["config"], config_bytes)
            self._write_snapshot(outputs["history"], history_bytes)
            return {
                "path": str(resolved_destination),
                "session_id": self.session_id,
                "files": {name: str(path) for name, path in outputs.items()},
            }
        except (OSError, UnicodeError, json.JSONDecodeError, RuntimeError, ValueError) as exc:
            raise InterfaceError(f"Could not create debug bundle: {exc}") from exc

    def make_replay(self, test_name: str) -> dict[str, Any]:
        """Create a scripted mock-agent replay from the active session file."""

        if not self.session_id:
            raise InterfaceError("No active session exists.")
        session_path = (
            self.config.sessions_dir / self.session_id / "session.json"
        )
        try:
            from aiix_test.replay_producer import (
                ReplayProducer,
                default_replay_directory,
            )

            destination, artifact = ReplayProducer.produce(
                session_path,
                test_name,
                destination_dir=default_replay_directory(self.config.workspace),
            )
            return {
                "path": str(destination),
                "test_name": str(artifact["test_name"]),
                "session_id": self.session_id,
                "actions": len(artifact.get("actions", [])),
                "actors": len(artifact.get("actors", [])),
            }
        except (OSError, ImportError, ValueError, json.JSONDecodeError) as exc:
            raise InterfaceError(f"Could not create replay: {exc}") from exc

    @staticmethod
    def _write_snapshot(destination: Path, content: bytes) -> None:
        """Atomically replace one file inside a debug bundle."""

        temporary_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="wb",
                dir=destination.parent,
                prefix=f".{destination.name}.",
                suffix=".tmp",
                delete=False,
            ) as temporary:
                temporary.write(content)
                temporary.flush()
                os.fsync(temporary.fileno())
                temporary_path = Path(temporary.name)
            os.replace(temporary_path, destination)
        finally:
            if temporary_path is not None and temporary_path.exists():
                try:
                    temporary_path.unlink()
                except OSError:
                    pass

    def _emit_response(self, response: InterfaceResponse) -> None:
        """Queue one frontend-local response in this frontend's own inbox."""

        self._client.inbox.note_response(response.to_dict())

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
            signature = self._client.send_message(parsed.content)
        except InterfaceError as exc:
            return error_response(parsed.raw_input, str(exc), code="SEND_FAILED")
        return conversation_response(parsed.raw_input, signature, self.session_id)

    def _dispatch_internal_command(self, parsed: ParsedInput) -> InterfaceResponse:
        """Resolve and execute one shared `/` command."""

        tool_call_prefix = "core.tool_call."
        is_direct_tool_call = parsed.command_name.startswith(tool_call_prefix)
        # `--help` expands one command family. It is handled before resolution so a
        # family that owns no command of its own -- `core`, `agent`, `debug` -- can
        # still answer it. Direct tool calls are exempt: `--help` there is an
        # argument the tool is entitled to receive.
        if not is_direct_tool_call and parsed.argument.strip() == "--help":
            return self._command_family_response(parsed)

        command = self._commands.get(parsed.command_name)
        if command is None:
            if is_direct_tool_call:
                tool_name = parsed.command_name[len(tool_call_prefix) :]
                if tool_name:
                    return self._dispatch_core_tool_call(parsed, tool_name)
            # A bare family name lists its commands, matching how the families that
            # do own a command (`/runtime`, `/temp`) already behave.
            if not parsed.argument.strip() and self._commands.descendants(
                parsed.command_name
            ):
                return self._command_family_response(parsed)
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

    def _command_family_response(self, parsed: ParsedInput) -> InterfaceResponse:
        """List every command at or below one name, for `--help` and bare families."""

        family = self._commands.descendants(parsed.command_name)
        if not family:
            return self._unknown_command_response(parsed)
        lines = [f"Commands under /{parsed.command_name}:"]
        lines.extend(f"  /{command.name} - {command.summary}" for command in family)
        return command_response(
            parsed.raw_input,
            "\n".join(lines),
            data={
                "parent": parsed.command_name,
                "commands": [
                    {"name": command.name, "summary": command.summary}
                    for command in family
                ],
            },
        )

    @staticmethod
    def _unknown_command_response(parsed: ParsedInput) -> InterfaceResponse:
        """Return the standard unknown-command response for dynamic misses."""

        return error_response(
            parsed.raw_input,
            f"Unknown command: /{parsed.command_name}. Type /help for a list.",
            code="UNKNOWN_COMMAND",
        )
