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

from typing import Callable

from aiix.orchestration.event_bus import EventBus
from aiix.orchestration.event_contract import (
    AgentInference,
    AgentMessage,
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
from aiix.runtime.cancellation import CancellationToken
from aiix.orchestration.tool_confirmation import ToolConfirmationBroker


class GatewayEventSink(RuntimeEventSink):
    """Carry runtime events out to the frontend, correlated to one request."""

    def __init__(
        self,
        bus: EventBus | None,
        request_id: str | None,
        source: Source = Source.ORCHESTRATOR,
        confirmation_broker: ToolConfirmationBroker | None = None,
        cancellation: CancellationToken | None = None,
        publish: "Callable[[Event], None] | None" = None,
    ) -> None:
        """Store the originating request correlation and where events go.

        `publish` is the Orchestrator's outbound route, which addresses each attached
        frontend by its interface port. Given one, this sink uses it, so run events
        take the same route as everything else outbound — and `bus` may then be None,
        because nothing here needs it. Without a publisher it writes to the bus
        directly, which is the pre-handshake path.
        """

        if bus is None and publish is None:
            raise ValueError("A gateway event sink needs a bus or a publisher.")

        self._bus = bus
        self._request_id = request_id
        self._source = source
        self._confirmation_broker = confirmation_broker
        self._cancellation = cancellation
        self._publish = publish

    @property
    def request_id(self) -> str | None:
        """Return the request id this sink correlates its events to."""

        return self._request_id

    def emit(
        self,
        event_type: EventType,
        payload: Payload,
        session_id: str | None = None,
        turn_signature: str | None = None,
        source: Source | None = None,
    ) -> None:
        """Send one event with request correlation to the attached frontends."""

        event = Event(
            type=event_type,
            source=source or self._source,
            payload=payload,
            request_id=self._request_id,
            session_id=session_id,
            turn_signature=turn_signature,
            final=event_type.closes_request,
        )
        if self._publish is not None:
            self._publish(event)
            return
        self._bus.emit(event)
    def on_run_status(
        self, session_id: str, runtime_id: str, turn_signature: str, status: str
    ) -> None:
        """Emit a run status indicator while the runtime is active."""

        self.emit(
            EventType.RUN_STATUS,
            RunStatus(status=status, runtime_id=runtime_id),
            session_id,
            turn_signature,
        )
    def on_agent_inference(
        self,
        session_id: str,
        runtime_id: str,
        turn_signature: str,
        phase: str,
        outcome: str | None = None,
    ) -> None:
        """Emit one agent inference lifecycle indicator."""

        self.emit(
            EventType.AGENT_INFERENCE,
            AgentInference(phase=phase, outcome=outcome, runtime_id=runtime_id),
            session_id,
            turn_signature,
        )

    def on_agent_message(
        self,
        session_id: str,
        runtime_id: str,
        turn_signature: str,
        info_id: str,
        content: str,
    ) -> None:
        """Emit assistant content before any tool lifecycle event for its turn."""

        self.emit(
            EventType.AGENT_MESSAGE,
            AgentMessage(
                info_id=info_id,
                content=content,
                runtime_id=runtime_id,
            ),
            session_id,
            turn_signature,
        )

    def on_tool_call_requested(self, request: ToolCallRequest) -> None:
        """Emit one indicator describing the model's requested tool call."""

        if request.requires_confirmation:
            if self._confirmation_broker is None:
                raise RuntimeError("No backend tool-confirmation broker is available.")
            self._confirmation_broker.register(request)

        self.emit(
            EventType.TOOL_CALL_REQUESTED,
            ToolCallRequested(
                signature=request.signature,
                tool_name=request.tool_name,
                arguments=request.arguments,
                requires_confirmation=request.requires_confirmation,
                confirmation_options=tuple(request.confirmation_options),
                runtime_id=request.runtime_id,
            ),
            request.session_id,
            request.turn_signature,
        )

    def await_tool_confirmation(self, request: ToolCallRequest) -> ToolApprovalDecision:
        """Pause the worker while the dispatch loop remains free to accept a reply."""

        if self._confirmation_broker is None:
            return ToolApprovalDecision(False, "No confirmation handler is available.")
        self.on_run_status(
            request.session_id,
            request.runtime_id,
            request.turn_signature,
            "waiting_instruction",
        )
        decision = self._confirmation_broker.wait(request, self._cancellation)
        self.on_run_status(
            request.session_id,
            request.runtime_id,
            request.turn_signature,
            "running",
        )
        return decision

    def on_tool_started(self, request: ToolCallRequest) -> None:
        """Emit one indicator describing a tool execution start."""

        self.emit(
            EventType.TOOL_STARTED,
            ToolStarted(
                signature=request.signature,
                tool_name=request.tool_name,
                stream_id=request.stream_id,
                runtime_id=request.runtime_id,
            ),
            request.session_id,
            request.turn_signature,
        )

    def on_tool_stream(self, request: ToolCallRequest, channel: str, content: str) -> None:
        """Emit one stdout/stderr stream chunk for a running tool."""

        self.emit(
            EventType.STREAM_CHUNK,
            StreamChunk(
                stream_id=request.stream_id or f"stream_{request.signature}",
                signature=request.signature,
                channel=channel,
                content=content,
                runtime_id=(
                    request.runtime_id
                    if isinstance(request, ToolCallRequest)
                    else request.source_runtime_id
                ),
            ),
            request.session_id,
            request.turn_signature,
        )

    def on_tool_completed(self, request: ToolCallRequest, result: ToolResult) -> None:
        """Emit one indicator describing a completed tool execution."""

        self.emit(
            EventType.TOOL_COMPLETED,
            ToolCompleted(
                signature=request.signature,
                tool_name=request.tool_name,
                return_code=result.return_code,
                result_status=(
                    str(result.output["status"])
                    if isinstance(result.output.get("status"), str)
                    else None
                ),
                stream_id=request.stream_id,
                runtime_id=request.runtime_id,
            ),
            request.session_id,
            request.turn_signature,
        )

    def on_tool_failed(self, request: ToolCallRequest, result: ToolResult) -> None:
        """Emit one indicator describing a failed tool execution."""

        self.emit(
            EventType.TOOL_FAILED,
            ToolFailed(
                signature=request.signature,
                tool_name=request.tool_name,
                error=result.error or "Unknown tool failure.",
                stream_id=request.stream_id,
                runtime_id=request.runtime_id,
            ),
            request.session_id,
            request.turn_signature,
        )

    def on_subagent_started(self, info: SubagentEventInfo) -> None:
        """Emit one indicator marking the start of a delegated subagent run."""

        self.emit(
            EventType.SUBAGENT_STARTED,
            SubagentStarted(
                subagent_type=info.subagent_type,
                subagent_runtime_id=info.subagent_runtime_id,
                parent_turn_signature=info.parent_turn_signature,
                parent_tool_signature=info.parent_tool_signature,
                task_name=info.task_name,
                task=info.task,
            ),
            info.parent_session_id,
            info.parent_turn_signature,
            source=Source.SUBAGENT,
        )
    def on_subagent_completed(self, info: SubagentEventInfo) -> None:
        """Emit one indicator marking a completed delegated subagent run."""

        self.emit(
            EventType.SUBAGENT_COMPLETED,
            SubagentCompleted(
                subagent_type=info.subagent_type,
                subagent_runtime_id=info.subagent_runtime_id,
                parent_turn_signature=info.parent_turn_signature,
                parent_tool_signature=info.parent_tool_signature,
                tool_calls=info.tool_calls,
                reference_count=info.reference_count,
                confidence=info.confidence,
            ),
            info.parent_session_id,
            info.parent_turn_signature,
            source=Source.SUBAGENT,
        )
    def on_subagent_failed(self, info: SubagentEventInfo) -> None:
        """Emit one indicator marking a failed delegated subagent run."""

        self.emit(
            EventType.SUBAGENT_FAILED,
            SubagentFailed(
                subagent_type=info.subagent_type,
                subagent_runtime_id=info.subagent_runtime_id,
                parent_turn_signature=info.parent_turn_signature,
                parent_tool_signature=info.parent_tool_signature,
                error=info.error or "Unknown subagent failure.",
            ),
            info.parent_session_id,
            info.parent_turn_signature,
            source=Source.SUBAGENT,
        )
