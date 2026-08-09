"""Translate agent-runtime activity into typed events on the `EventBus`.

`GatewayEventSink` is the runtime's view of the output plane. One sink is created
per run (and one per tool execution, bound to the same originating request), and it
pushes `Event` objects onto the shared bus.

The sink is bound to the request that originated the work, so every emitted event
carries the same `request_id` for correlation. Session and run ids come from the
runtime's own call arguments, so a sink bound to a parent request still emits
correctly-scoped events for a nested subagent run.

A run's shell tools stream stdout/stderr from helper threads; each emit is just a
thread-safe `queue` put, and the single-consumer output plane preserves the order in
which the chunks arrive.
"""

from __future__ import annotations

from aiix.orchestration.event_bus import EventBus
from aiix.orchestration.event_contract import (
    AgentInference,
    Event,
    EventType,
    Payload,
    RunStatus,
    Source,
    StreamChunk,
    SubagentCompleted,
    SubagentFailed,
    SubagentStarted,
    ToolCallRequested,
    ToolCompleted,
    ToolFailed,
    ToolStarted,
)
from aiix.runtime.agent import (
    RuntimeEventSink,
    SubagentEventInfo,
    ToolApprovalDecision,
    ToolCallRequest,
)
from aiix.runtime.tool_registry import ToolResult


class GatewayEventSink(RuntimeEventSink):
    """Push runtime events onto the shared `EventBus` output plane."""

    def __init__(
        self,
        bus: EventBus,
        request_id: str | None,
        source: Source = Source.ORCHESTRATOR,
    ) -> None:
        """Store the originating request correlation and the event bus."""

        self._bus = bus
        self._request_id = request_id
        self._source = source

    @property
    def request_id(self) -> str | None:
        """Return the request id this sink correlates its events to."""

        return self._request_id

    def emit(
        self,
        event_type: EventType,
        payload: Payload,
        session_id: str | None = None,
        run_id: str | None = None,
        source: Source | None = None,
    ) -> None:
        """Push one event with request correlation onto the output plane."""

        self._bus.emit(
            Event(
                type=event_type,
                source=source or self._source,
                payload=payload,
                request_id=self._request_id,
                session_id=session_id,
                run_id=run_id,
            )
        )

    def on_run_status(
        self, session_id: str, agent_id: str, run_id: str, status: str
    ) -> None:
        """Emit a run status indicator while the runtime is active."""

        self.emit(
            EventType.RUN_STATUS,
            RunStatus(status=status, agent_id=agent_id),
            session_id,
            run_id,
        )

    def on_agent_inference(
        self,
        session_id: str,
        agent_id: str,
        run_id: str,
        phase: str,
        outcome: str | None = None,
    ) -> None:
        """Emit one agent inference lifecycle indicator."""

        self.emit(
            EventType.AGENT_INFERENCE,
            AgentInference(phase=phase, outcome=outcome, agent_id=agent_id),
            session_id,
            run_id,
        )

    def on_tool_call_requested(self, request: ToolCallRequest) -> None:
        """Emit one indicator describing the model's requested tool call."""

        self.emit(
            EventType.TOOL_CALL_REQUESTED,
            ToolCallRequested(
                tool_call_id=request.tool_call_id,
                tool_name=request.tool_name,
                arguments=request.arguments,
                requires_confirmation=request.requires_confirmation,
                agent_message=request.agent_message,
                confirmation_options=tuple(request.confirmation_options),
                agent_id=request.agent_id,
            ),
            request.session_id,
            request.run_id,
        )

    def await_tool_confirmation(self, request: ToolCallRequest) -> ToolApprovalDecision:
        """Return a placeholder decision until interactive confirmation is implemented."""

        _ = request
        return ToolApprovalDecision(
            approved=False,
            message="Interactive tool confirmation is not implemented in the orchestrator yet.",
        )

    def on_tool_started(self, request: ToolCallRequest) -> None:
        """Emit one indicator describing a tool execution start."""

        self.emit(
            EventType.TOOL_STARTED,
            ToolStarted(
                tool_call_id=request.tool_call_id,
                tool_name=request.tool_name,
                stream_id=request.stream_id,
                agent_id=request.agent_id,
            ),
            request.session_id,
            request.run_id,
        )

    def on_tool_stream(self, request: ToolCallRequest, channel: str, content: str) -> None:
        """Emit one stdout/stderr stream chunk for a running tool."""

        self.emit(
            EventType.STREAM_CHUNK,
            StreamChunk(
                stream_id=request.stream_id or f"stream_{request.tool_call_id}",
                tool_call_id=request.tool_call_id,
                channel=channel,
                content=content,
                agent_id=request.agent_id,
            ),
            request.session_id,
            request.run_id,
        )

    def on_tool_completed(self, request: ToolCallRequest, result: ToolResult) -> None:
        """Emit one indicator describing a completed tool execution."""

        self.emit(
            EventType.TOOL_COMPLETED,
            ToolCompleted(
                tool_call_id=request.tool_call_id,
                tool_name=request.tool_name,
                return_code=result.return_code,
                stream_id=request.stream_id,
                agent_id=request.agent_id,
            ),
            request.session_id,
            request.run_id,
        )

    def on_tool_failed(self, request: ToolCallRequest, result: ToolResult) -> None:
        """Emit one indicator describing a failed tool execution."""

        self.emit(
            EventType.TOOL_FAILED,
            ToolFailed(
                tool_call_id=request.tool_call_id,
                tool_name=request.tool_name,
                error=result.error or "Unknown tool failure.",
                stream_id=request.stream_id,
                agent_id=request.agent_id,
            ),
            request.session_id,
            request.run_id,
        )

    def on_subagent_started(self, info: SubagentEventInfo) -> None:
        """Emit one indicator marking the start of a delegated subagent run."""

        self.emit(
            EventType.SUBAGENT_STARTED,
            SubagentStarted(
                subagent_type=info.subagent_type,
                subagent_agent_id=info.subagent_agent_id,
                parent_run_id=info.parent_run_id,
                parent_tool_call_id=info.parent_tool_call_id,
                task_name=info.task_name,
                task=info.task,
            ),
            info.parent_session_id,
            info.parent_run_id,
            source=Source.SUBAGENT,
        )

    def on_subagent_completed(self, info: SubagentEventInfo) -> None:
        """Emit one indicator marking a completed delegated subagent run."""

        self.emit(
            EventType.SUBAGENT_COMPLETED,
            SubagentCompleted(
                subagent_type=info.subagent_type,
                subagent_agent_id=info.subagent_agent_id,
                parent_run_id=info.parent_run_id,
                parent_tool_call_id=info.parent_tool_call_id,
                tool_calls=info.tool_calls,
                reference_count=info.reference_count,
                confidence=info.confidence,
            ),
            info.parent_session_id,
            info.parent_run_id,
            source=Source.SUBAGENT,
        )

    def on_subagent_failed(self, info: SubagentEventInfo) -> None:
        """Emit one indicator marking a failed delegated subagent run."""

        self.emit(
            EventType.SUBAGENT_FAILED,
            SubagentFailed(
                subagent_type=info.subagent_type,
                subagent_agent_id=info.subagent_agent_id,
                parent_run_id=info.parent_run_id,
                parent_tool_call_id=info.parent_tool_call_id,
                error=info.error or "Unknown subagent failure.",
            ),
            info.parent_session_id,
            info.parent_run_id,
            source=Source.SUBAGENT,
        )
