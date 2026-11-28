"""Translate agent-runtime activity into addressed packages for the frontend.

`GatewayEventSink` is the runtime's view of the outbound route. One sink is created
per run (and one per tool execution, bound to the same originating request), and it
sends `PortPackage` objects out through the Orchestrator's publish route.

The sink is bound to the frontend signature that originated the work, so every
emitted package carries the same `signature` for correlation. Session and run ids come from the
runtime's own call arguments, so a sink bound to a parent request still emits
correctly-scoped packages for a nested subagent run.

A run's shell tools stream stdout/stderr from helper threads; each emit is just a
thread-safe `queue` put into the receiving frontend's inbox, whose single consumer
preserves the order in which the chunks arrive.
"""

from __future__ import annotations

from typing import Callable

from aiix.orchestration.event_contract import (
    AgentInference,
    AgentMessage,
    MemoryIntegration,
    Payload,
    RunStatus,
    ShellJobStarted,
    Source,
    StreamChunk,
    SubagentCompleted,
    SubagentFailed,
    SubagentStarted,
    SubagentIterationLimit,
    SubagentYielded,
    ToolCallRequested,
    ToolCompleted,
    ToolFailed,
    ToolStarted,
    build_workflow_package,
)
from aiix.orchestration.ports import InterfaceEndpoint, PortPackage
from aiix.runtime.agent import (
    RuntimeEventSink,
    SubagentEventInfo,
    ToolCallRequest,
)
from aiix.runtime.tool_registry import ToolResult
from aiix.runtime.cancellation import CancellationToken


class GatewayEventSink(RuntimeEventSink):
    """Carry runtime events out to the frontend, correlated to one request."""

    def __init__(
        self,
        signature: str | None,
        source: Source = Source.ORCHESTRATOR,
        cancellation: CancellationToken | None = None,
        publish: "Callable[[PortPackage], None] | None" = None,
    ) -> None:
        """Store the originating request correlation and where events go.

        `publish` is the Orchestrator's outbound route, which addresses each attached
        frontend by its interface port. It is the only way out: there is no plane to
        write to, so a sink without a publisher could not deliver anything and saying
        so here beats discovering it as silence.
        """

        if publish is None:
            raise ValueError("A gateway event sink needs a publisher.")

        self._signature = signature
        self._source = source
        self._cancellation = cancellation
        self._publish = publish

    @property
    def signature(self) -> str | None:
        """Return the frontend lifecycle signature this sink correlates."""

        return self._signature

    def emit(
        self,
        data_type: InterfaceEndpoint.PortDataType,
        payload: Payload,
        session_id: str | None = None,
        *,
        source: Source | None = None,
    ) -> None:
        """Send one package with request correlation to attached frontends."""

        package = build_workflow_package(
            data_type,
            payload,
            source=source or self._source,
            signature=self._signature,
            session_id=session_id,
            final=data_type.closes_request,
        )
        self._publish(package)

    def on_run_status(
        self, session_id: str, runtime_id: str, turn_signature: str, status: str
    ) -> None:
        """Emit a run status indicator while the runtime is active."""

        self.emit(
            InterfaceEndpoint.PortDataType.RUN_STATUS,
            RunStatus(status=status, runtime_id=runtime_id),
            session_id,
        )
    def on_agent_inference(
        self,
        session_id: str,
        runtime_id: str,
        turn_signature: str,
        phase: str,
        outcome: str | None = None,
        context_tokens: int | None = None,
        context_window: int | None = None,
    ) -> None:
        """Emit one agent inference lifecycle indicator."""

        self.emit(
            InterfaceEndpoint.PortDataType.AGENT_INFERENCE,
            AgentInference(
                phase=phase,
                outcome=outcome,
                runtime_id=runtime_id,
                context_tokens=context_tokens,
                context_window=context_window,
            ),
            session_id,
        )

    def on_memory_integration(
        self,
        session_id: str,
        runtime_id: str,
        turn_signature: str,
        status: str,
        lessons: int = 0,
        stored: int = 0,
    ) -> None:
        """Emit one memory integration progress indicator."""

        _ = turn_signature
        self.emit(
            InterfaceEndpoint.PortDataType.MEMORY_INTEGRATION,
            MemoryIntegration(
                status=status, lessons=lessons, stored=stored, runtime_id=runtime_id
            ),
            session_id,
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
            InterfaceEndpoint.PortDataType.AGENT_MESSAGE,
            AgentMessage(
                info_id=info_id,
                content=content,
                runtime_id=runtime_id,
            ),
            session_id,
        )

    def on_tool_call_requested(self, request: ToolCallRequest) -> None:
        """Emit one indicator describing the model's requested tool call.

        For a confirmation-required call this event *is* the ask. The agent has already
        opened the matching request on its own controller, so nothing here tracks who
        is waiting — the requester does.
        """

        self.emit(
            InterfaceEndpoint.PortDataType.TOOL_CALL_REQUESTED,
            ToolCallRequested(
                signature=request.signature,
                tool_name=request.tool_name,
                arguments=request.arguments,
                requires_confirmation=request.requires_confirmation,
                confirmation_options=tuple(request.confirmation_options),
                runtime_id=request.runtime_id,
            ),
            request.session_id,
        )

    def on_tool_started(self, request: ToolCallRequest) -> None:
        """Emit one indicator describing a tool execution start."""

        self.emit(
            InterfaceEndpoint.PortDataType.TOOL_STARTED,
            ToolStarted(
                signature=request.signature,
                tool_name=request.tool_name,
                stream_id=request.stream_id,
                runtime_id=request.runtime_id,
            ),
            request.session_id,
        )

    def on_tool_stream(self, request: ToolCallRequest, channel: str, content: str) -> None:
        """Emit one stdout/stderr stream chunk for a running tool."""

        self.emit(
            InterfaceEndpoint.PortDataType.STREAM_CHUNK,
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
        )

    def on_tool_completed(self, request: ToolCallRequest, result: ToolResult) -> None:
        """Emit one indicator describing a completed tool execution."""

        self.emit(
            InterfaceEndpoint.PortDataType.TOOL_COMPLETED,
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
        )

    def on_shell_job_started(self, session_id: str, signature: str) -> None:
        """Emit the detached-job acknowledgement instead of foreground success."""

        self.emit(
            InterfaceEndpoint.PortDataType.SHELL_JOB_STARTED,
            ShellJobStarted(signature=signature),
            session_id,
        )

    def on_tool_failed(self, request: ToolCallRequest, result: ToolResult) -> None:
        """Emit one indicator describing a failed tool execution."""

        self.emit(
            InterfaceEndpoint.PortDataType.TOOL_FAILED,
            ToolFailed(
                signature=request.signature,
                tool_name=request.tool_name,
                error=result.error or "Unknown tool failure.",
                stream_id=request.stream_id,
                runtime_id=request.runtime_id,
            ),
            request.session_id,
        )

    def on_subagent_started(self, info: SubagentEventInfo) -> None:
        """Emit one indicator marking the start of a delegated subagent run."""

        self.emit(
            InterfaceEndpoint.PortDataType.SUBAGENT_STARTED,
            SubagentStarted(
                subagent_area=info.subagent_area,
                subagent_runtime_id=info.subagent_runtime_id,
                parent_signature=info.parent_signature,
                parent_tool_signature=info.parent_tool_signature,
                task_name=info.task_name,
                task=info.task,
            ),
            info.parent_session_id,
            source=Source.SUBAGENT,
        )
    def on_subagent_completed(self, info: SubagentEventInfo) -> None:
        """Emit one indicator marking a completed delegated subagent run."""

        self.emit(
            InterfaceEndpoint.PortDataType.SUBAGENT_COMPLETED,
            SubagentCompleted(
                subagent_area=info.subagent_area,
                subagent_runtime_id=info.subagent_runtime_id,
                parent_signature=info.parent_signature,
                parent_tool_signature=info.parent_tool_signature,
                tool_calls=info.tool_calls,
                reference_count=info.reference_count,
                confidence=info.confidence,
            ),
            info.parent_session_id,
            source=Source.SUBAGENT,
        )
    def on_subagent_yielded(self, info: SubagentEventInfo) -> None:
        """Emit one indicator marking an explicit subagent handoff."""

        self.emit(
            InterfaceEndpoint.PortDataType.SUBAGENT_YIELDED,
            SubagentYielded(
                subagent_area=info.subagent_area,
                subagent_runtime_id=info.subagent_runtime_id,
                parent_signature=info.parent_signature,
                parent_tool_signature=info.parent_tool_signature,
                summary=info.summary or "Subagent yielded to its parent.",
                handoff_job_signatures=info.handoff_job_signatures,
                tool_calls=info.tool_calls,
            ),
            info.parent_session_id,
            source=Source.SUBAGENT,
        )
    def on_subagent_iteration_limit(self, info: SubagentEventInfo) -> None:
        """Emit one indicator for a subagent that stopped at its iteration limit."""

        self.emit(
            InterfaceEndpoint.PortDataType.SUBAGENT_ITERATION_LIMIT,
            SubagentIterationLimit(
                subagent_area=info.subagent_area,
                subagent_runtime_id=info.subagent_runtime_id,
                parent_signature=info.parent_signature,
                parent_tool_signature=info.parent_tool_signature,
                summary=info.summary or "",
                looks_stuck=info.looks_stuck,
                tool_calls=info.tool_calls,
            ),
            info.parent_session_id,
            source=Source.SUBAGENT,
        )
    def on_subagent_failed(self, info: SubagentEventInfo) -> None:
        """Emit one indicator marking a failed delegated subagent run."""

        self.emit(
            InterfaceEndpoint.PortDataType.SUBAGENT_FAILED,
            SubagentFailed(
                subagent_area=info.subagent_area,
                subagent_runtime_id=info.subagent_runtime_id,
                parent_signature=info.parent_signature,
                parent_tool_signature=info.parent_tool_signature,
                error=info.error or "Unknown subagent failure.",
            ),
            info.parent_session_id,
            source=Source.SUBAGENT,
        )
