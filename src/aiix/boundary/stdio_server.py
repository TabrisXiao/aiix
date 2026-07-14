"""Simple stdio server for the aiix prototype protocol."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import BinaryIO

from aiix.bootstrap import build_application
from aiix.config.session_config import SessionConfigurationError
from aiix.domain.protocol import (
    ProtocolMessage,
    build_agent_inference_event,
    build_backend_status_event,
    build_error_signal,
    build_run_response_event,
    build_run_status_event,
    build_session_status_event,
    build_session_updated_event,
    build_signal_accepted,
    build_subagent_completed_event,
    build_subagent_failed_event,
    build_subagent_started_event,
    build_tool_call_requested_event,
    build_tool_completed_event,
    build_tool_failed_event,
    build_tool_started_event,
)
from aiix.runtime.agent import (
    RuntimeEventSink,
    SubagentEventInfo,
    ToolApprovalDecision,
    ToolCallRequest,
)
from aiix.runtime.tool_registry import ToolResult

from .stdio_transport import (
    JSON_CONTENT_TYPE,
    parse_json_frame,
    read_frame,
    write_json_frame,
    write_text_frame,
)

APP = build_application(Path.cwd() / "data")


class StdioRuntimeEventSink(RuntimeEventSink):
    """Emit runtime events as framed stdio control and stream messages."""

    def __init__(
        self,
        request: ProtocolMessage,
        output_stream: BinaryIO,
    ) -> None:
        """Store the request correlation and output stream for this run."""

        self._request = request
        self._output_stream = output_stream
        self._sequence = 1

    def emit_control_message(self, message: ProtocolMessage) -> None:
        """Write one control-plane protocol message with a stable sequence number."""

        message.sequence = self._sequence
        self._sequence += 1
        write_json_frame(self._output_stream, message.to_dict())

    def emit_stream_chunk(
        self,
        request: ToolCallRequest,
        channel: str,
        content: str,
    ) -> None:
        """Write one stream-plane stdout/stderr chunk frame."""

        headers = {
            "X-Stream-Id": request.stream_id or f"stream_{request.tool_call_id}",
            "X-Tool-Call-Id": request.tool_call_id,
            "X-Channel": channel,
            "X-Sequence": str(self._sequence),
            "X-Request-Id": str(self._request.request_id or ""),
            "X-Session-Id": request.session_id,
            "X-Run-Id": request.run_id,
        }
        self._sequence += 1
        write_text_frame(self._output_stream, content, headers=headers)

    def on_run_status(self, session_id: str, run_id: str, status: str) -> None:
        """Emit a run status event while the runtime is active."""

        self.emit_control_message(
            build_run_status_event(
                self._request,
                session_id=session_id,
                run_id=run_id,
                status=status,
            )
        )

    def on_agent_inference(
        self,
        session_id: str,
        run_id: str,
        phase: str,
        outcome: str | None = None,
    ) -> None:
        """Emit one agent inference lifecycle event."""

        self.emit_control_message(
            build_agent_inference_event(
                self._request,
                session_id=session_id,
                run_id=run_id,
                phase=phase,
                outcome=outcome,
            )
        )

    def on_tool_call_requested(self, request: ToolCallRequest) -> None:
        """Emit one event describing the model's requested tool call."""

        self.emit_control_message(
            build_tool_call_requested_event(
                self._request,
                session_id=request.session_id,
                run_id=request.run_id,
                tool_call_id=request.tool_call_id,
                tool_name=request.tool_name,
                arguments=request.arguments,
                agent_message=request.agent_message,
                requires_confirmation=request.requires_confirmation,
                confirmation_options=request.confirmation_options,
            )
        )

    def await_tool_confirmation(self, request: ToolCallRequest) -> ToolApprovalDecision:
        """Return a placeholder decision until interactive confirmation is implemented."""

        _ = request
        return ToolApprovalDecision(
            approved=False,
            message="Interactive tool confirmation is not implemented in the stdio server yet.",
        )

    def on_tool_started(self, request: ToolCallRequest) -> None:
        """Emit one event describing a tool execution start."""

        self.emit_control_message(
            build_tool_started_event(
                self._request,
                session_id=request.session_id,
                run_id=request.run_id,
                tool_call_id=request.tool_call_id,
                tool_name=request.tool_name,
                stream_id=request.stream_id,
            )
        )

    def on_tool_stream(
        self,
        request: ToolCallRequest,
        channel: str,
        content: str,
    ) -> None:
        """Emit one stdout/stderr stream chunk for a running tool."""

        self.emit_stream_chunk(request, channel, content)

    def on_tool_completed(self, request: ToolCallRequest, result: ToolResult) -> None:
        """Emit one event describing a successful or completed tool execution."""

        self.emit_control_message(
            build_tool_completed_event(
                self._request,
                session_id=request.session_id,
                run_id=request.run_id,
                tool_call_id=request.tool_call_id,
                tool_name=request.tool_name,
                return_code=result.return_code,
                stream_id=request.stream_id,
            )
        )

    def on_tool_failed(self, request: ToolCallRequest, result: ToolResult) -> None:
        """Emit one event describing a failed tool execution."""

        self.emit_control_message(
            build_tool_failed_event(
                self._request,
                session_id=request.session_id,
                run_id=request.run_id,
                tool_call_id=request.tool_call_id,
                tool_name=request.tool_name,
                error=result.error or "Unknown tool failure.",
                stream_id=request.stream_id,
            )
        )

    def on_subagent_started(self, info: SubagentEventInfo) -> None:
        """Emit one event marking the start of a delegated subagent run."""

        self.emit_control_message(
            build_subagent_started_event(
                self._request,
                parent_session_id=info.parent_session_id,
                parent_run_id=info.parent_run_id,
                parent_tool_call_id=info.parent_tool_call_id,
                subagent_session_id=info.subagent_session_id,
                subagent_type=info.subagent_type,
                task=info.task,
            )
        )

    def on_subagent_completed(self, info: SubagentEventInfo) -> None:
        """Emit one event marking a completed delegated subagent run."""

        self.emit_control_message(
            build_subagent_completed_event(
                self._request,
                parent_session_id=info.parent_session_id,
                parent_run_id=info.parent_run_id,
                parent_tool_call_id=info.parent_tool_call_id,
                subagent_session_id=info.subagent_session_id,
                subagent_type=info.subagent_type,
                tool_calls=info.tool_calls,
                reference_count=info.reference_count,
                confidence=info.confidence,
            )
        )

    def on_subagent_failed(self, info: SubagentEventInfo) -> None:
        """Emit one event marking a failed delegated subagent run."""

        self.emit_control_message(
            build_subagent_failed_event(
                self._request,
                parent_session_id=info.parent_session_id,
                parent_run_id=info.parent_run_id,
                parent_tool_call_id=info.parent_tool_call_id,
                subagent_session_id=info.subagent_session_id,
                subagent_type=info.subagent_type,
                error=info.error or "Unknown subagent failure.",
            )
        )


def emit_message(message: ProtocolMessage, output_stream: BinaryIO) -> None:
    """Write one control-plane protocol message as a framed JSON payload."""

    write_json_frame(output_stream, message.to_dict())


def handle_message(request: ProtocolMessage, output_stream: BinaryIO) -> None:
    """Handle one incoming protocol request."""

    if request.type == "request.backend.status_check":
        emit_message(build_signal_accepted(request), output_stream)
        emit_message(build_backend_status_event(request, status="ready"), output_stream)
        return

    if request.type == "request.session.create":
        session_config = request.data.get("session_config")
        if session_config is not None and not isinstance(session_config, dict):
            emit_message(
                build_error_signal(
                    request=request,
                    code="INVALID_REQUEST",
                    message="Field 'session_config' must be an object when provided.",
                    recoverable=True,
                ),
                output_stream,
            )
            return

        title = str(request.data.get("title") or "New Session")
        session = APP.session_service.create_session(title=title, session_config=session_config)
        emit_message(
            build_signal_accepted(
                request,
                session_id=session.session_id,
                summary="Session created.",
            ),
            output_stream,
        )
        emit_message(
            build_session_status_event(request, session_id=session.session_id, status="created"),
            output_stream,
        )
        return

    if request.type == "request.run.message":
        content = request.data.get("content")
        if not isinstance(content, str) or not content.strip():
            emit_message(
                build_error_signal(
                    request=request,
                    code="INVALID_REQUEST",
                    message="Field 'content' must be a non-empty string.",
                    recoverable=True,
                ),
                output_stream,
            )
            return

        session_config = request.data.get("session_config")
        if session_config is not None and not isinstance(session_config, dict):
            emit_message(
                build_error_signal(
                    request=request,
                    code="INVALID_REQUEST",
                    message="Field 'session_config' must be an object when provided.",
                    recoverable=True,
                ),
                output_stream,
            )
            return

        session_id = request.session_id or request.data.get("session_id")
        created_session = False
        try:
            event_sink = StdioRuntimeEventSink(request, output_stream)
            if session_id:
                session = APP.session_service.get_session(str(session_id))
                if session_config:
                    session = APP.session_service.update_session_config(str(session_id), session_config)
            else:
                title = str(request.data.get("title") or content.strip()[:40] or "New Session")
                session = APP.session_service.create_session(title=title, session_config=session_config)
                session_id = session.session_id
                created_session = True

            event_sink.emit_control_message(
                build_signal_accepted(
                    request,
                    session_id=str(session_id),
                    summary="Run accepted.",
                )
            )
            if created_session:
                event_sink.emit_control_message(
                    build_session_status_event(request, session_id=str(session_id), status="created"),
                )

            if _should_run_initial_triage(session, session_config):
                triage_decision = APP.triage_service.triage_first_message(
                    user_message=content,
                    session_config=session.session_config,
                )
                session = APP.session_service.apply_triage_result(
                    session_id=str(session_id),
                    title=triage_decision.session_title,
                    triage_config={
                        "agent_category": triage_decision.category,
                        "instruction_names": triage_decision.instruction_names,
                    },
                )
                event_sink.emit_control_message(
                    build_session_updated_event(
                        request,
                        session_id=str(session_id),
                        title=session.title,
                        session_config=session.session_config,
                        session_metadata=session.session_metadata,
                        title_source="triage",
                    )
                )

            result = APP.runtime.run_message_with_config(
                session_id=str(session_id),
                user_message=content,
                session_config=session_config,
                event_sink=event_sink,
            )
            event_sink.emit_control_message(
                build_run_status_event(
                    request,
                    session_id=result.session_id,
                    run_id=result.run_id,
                    status="completed",
                )
            )
            updated_session = APP.session_service.get_session(result.session_id)
            event_sink.emit_control_message(
                build_session_updated_event(
                    request,
                    session_id=result.session_id,
                    title=updated_session.title,
                    session_config=updated_session.session_config,
                    session_metadata=result.session_metadata,
                    title_source="backend",
                )
            )
            event_sink.emit_control_message(
                build_run_response_event(
                    request,
                    session_id=result.session_id,
                    run_id=result.run_id,
                    content=result.response_text,
                )
            )
            return
        except (SessionConfigurationError, RuntimeError) as exc:
            emit_message(
                build_error_signal(
                    request=request,
                    code="REQUEST_FAILED",
                    message=str(exc),
                    recoverable=True,
                ),
                output_stream,
            )
            return

    if request.type == "request.tool.confirm":
        emit_message(
            build_error_signal(
                request=request,
                code="NOT_IMPLEMENTED",
                message="Interactive tool confirmation is not implemented yet.",
                recoverable=True,
            ),
            output_stream,
        )
        return

    if request.type == "request.session.stop":
        session_id = request.session_id or request.data.get("session_id")
        if not session_id:
            emit_message(
                build_error_signal(
                    request=request,
                    code="INVALID_REQUEST",
                    message="A session_id is required to stop a session.",
                    recoverable=True,
                ),
                output_stream,
            )
            return

        try:
            APP.session_service.touch_session(str(session_id), status="stopped")
            emit_message(
                build_signal_accepted(
                    request,
                    session_id=str(session_id),
                    summary="Session stopped.",
                ),
                output_stream,
            )
            emit_message(
                build_session_status_event(request, session_id=str(session_id), status="stopped"),
                output_stream,
            )
            return
        except RuntimeError as exc:
            emit_message(
                build_error_signal(
                    request=request,
                    code="REQUEST_FAILED",
                    message=str(exc),
                    recoverable=True,
                ),
                output_stream,
            )
            return

    if request.type == "request.run.stop":
        session_id = request.session_id or request.data.get("session_id")
        if not session_id:
            emit_message(
                build_error_signal(
                    request=request,
                    code="INVALID_REQUEST",
                    message="A session_id is required to stop a run.",
                    recoverable=True,
                ),
                output_stream,
            )
            return

        active_run = APP.run_service.get_active_run(str(session_id))
        if active_run is None:
            emit_message(
                build_error_signal(
                    request=request,
                    code="INVALID_REQUEST",
                    message="No active run exists for the requested session.",
                    recoverable=True,
                ),
                output_stream,
            )
            return

        APP.run_service.interrupt_run(active_run.run_id)
        emit_message(
            build_signal_accepted(
                request,
                session_id=str(session_id),
                run_id=active_run.run_id,
                summary="Run interrupted.",
            ),
            output_stream,
        )
        emit_message(
            build_run_status_event(
                request,
                session_id=str(session_id),
                run_id=active_run.run_id,
                status="interrupted",
            ),
            output_stream,
        )
        return

    emit_message(
        build_error_signal(
            request=request,
            code="NOT_IMPLEMENTED",
            message=f"Request type '{request.type}' is not implemented yet.",
            recoverable=True,
        ),
        output_stream,
    )


def run_stdio_server(
    input_stream: BinaryIO | None = None,
    output_stream: BinaryIO | None = None,
) -> int:
    """Run the framed stdio server loop."""

    active_input = input_stream or sys.stdin.buffer
    active_output = output_stream or sys.stdout.buffer

    while True:
        try:
            frame = read_frame(active_input)
            if frame is None:
                break
            if frame.content_type != JSON_CONTENT_TYPE:
                raise ValueError(f"Unsupported incoming content type: {frame.content_type}")

            payload = parse_json_frame(frame)
            request = ProtocolMessage.from_dict(payload)
            handle_message(request, active_output)
        except Exception as exc:  # noqa: BLE001
            fallback = ProtocolMessage.build_standalone_error(
                code="INVALID_MESSAGE",
                message=str(exc),
            )
            emit_message(fallback, active_output)

    return 0


def _should_run_initial_triage(
    session,
    incoming_session_config: dict[str, object] | None,
) -> bool:
    """Return whether the backend should classify the session before first run.

    Triage should happen only once per session unless a future explicit
    change-agent command resets the classification. If the caller already sent
    an explicit profile or instruction chain, the backend respects that choice.
    """

    if not hasattr(session, "session_config"):
        return False

    session_config = session.session_config
    if isinstance(session_config, dict):
        existing_category = session_config.get("agent_category")
        if isinstance(existing_category, str) and existing_category.strip():
            return False

    if not isinstance(incoming_session_config, dict):
        return True

    explicit_category = incoming_session_config.get("agent_category")
    if isinstance(explicit_category, str) and explicit_category.strip():
        return False

    explicit_instruction_names = incoming_session_config.get("instruction_names")
    if isinstance(explicit_instruction_names, list) and any(
        isinstance(item, str) and item.strip() for item in explicit_instruction_names
    ):
        return False

    return True
