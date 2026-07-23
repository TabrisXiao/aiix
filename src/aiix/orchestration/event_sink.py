"""Translate agent-runtime events into gateway messages on the `InterfaceIO`.

`GatewayEventSink` is the runtime's view of the output plane. One sink is created
per run (and one per tool execution, bound to the same originating request), and it
pushes protocol messages and stream chunks onto the shared `InterfaceIO`. It
replaces the transport-specific `OutputChannel`/`CoreRuntimeEventSink` pair from the
old application core: the only difference is the destination — an in-memory queue
instead of a wire.

A run's shell tools stream stdout/stderr from helper threads, so the sink guards
its sequence counter with a lock to keep chunk ordering and control messages
consistent.
"""

from __future__ import annotations

import threading

from aiix.domain.protocol import (
    ProtocolMessage,
    build_agent_inference_event,
    build_run_status_event,
    build_subagent_completed_event,
    build_subagent_failed_event,
    build_subagent_started_event,
    build_tool_call_requested_event,
    build_tool_completed_event,
    build_tool_failed_event,
    build_tool_started_event,
)
from aiix.orchestration.io import InterfaceIO
from aiix.runtime.agent import (
    RuntimeEventSink,
    SubagentEventInfo,
    ToolApprovalDecision,
    ToolCallRequest,
)
from aiix.runtime.tool_registry import ToolResult


class GatewayEventSink(RuntimeEventSink):
    """Push runtime events onto the shared `InterfaceIO` output plane.

    The sink is bound to the request that originated the work so every emitted
    message carries the same `request_id` for correlation. Session and run ids come
    from the runtime's own call arguments, so a sink bound to a parent request still
    emits correctly-scoped events for a nested subagent run.
    """

    def __init__(self, request: ProtocolMessage, io: InterfaceIO) -> None:
        """Store the originating request correlation and the output conduit."""

        self._request = request
        self._io = io
        self._sequence = 1
        self._lock = threading.Lock()

    @property
    def request(self) -> ProtocolMessage:
        """Return the request this sink is correlated to."""

        return self._request

    def emit_control_message(self, message: ProtocolMessage) -> None:
        """Push one control-plane protocol message with a stable sequence number."""

        with self._lock:
            message.sequence = self._sequence
            self._sequence += 1
            self._io.emit_event(message.to_dict())

    def emit_stream_chunk(self, request: ToolCallRequest, channel: str, content: str) -> None:
        """Push one stream-plane stdout/stderr chunk frame."""

        with self._lock:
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
            self._io.emit_stream(headers, content)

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
            message="Interactive tool confirmation is not implemented in the orchestrator yet.",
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

    def on_tool_stream(self, request: ToolCallRequest, channel: str, content: str) -> None:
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
