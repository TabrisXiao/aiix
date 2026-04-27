"""Agent runtime for the aiix prototype."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Protocol

from aiix.application.run_service import RunService
from aiix.application.session_service import SessionService
from aiix.domain.models import MessageRecord
from aiix.runtime.agentic_context_engineering import AgenticContextEngineer
from aiix.runtime.memory import SimpleMemoryService
from aiix.runtime.model_gateway import ModelGateway, ModelMessage, RequestedToolCall
from aiix.runtime.tool_policy import AllowAllToolCallPolicy, ToolCallPolicy
from aiix.runtime.tool_registry import ToolExecutionContext, ToolRegistry, ToolResult


@dataclass(slots=True)
class AgentRunResult:
    """Summarize the result of one agent runtime loop."""

    run_id: str
    session_id: str
    response_text: str
    tool_call_count: int
    status: str


@dataclass(slots=True)
class ToolCallRequest:
    """Describe one tool call before execution starts."""

    run_id: str
    session_id: str
    tool_call_id: str
    tool_name: str
    arguments: dict[str, object] = field(default_factory=dict)
    agent_message: str | None = None
    requires_confirmation: bool = False
    confirmation_options: list[str] = field(default_factory=list)
    stream_id: str | None = None


@dataclass(slots=True)
class ToolApprovalDecision:
    """Represent one UI-side decision for a confirmation-required tool call."""

    approved: bool
    message: str | None = None


class RuntimeEventSink(Protocol):
    """Define the events the runtime may emit while handling one run."""

    def on_run_status(self, session_id: str, run_id: str, status: str) -> None:
        """Receive one run status transition."""

    def on_agent_inference(
        self,
        session_id: str,
        run_id: str,
        phase: str,
        outcome: str | None = None,
    ) -> None:
        """Receive one agent inference lifecycle event."""

    def on_tool_call_requested(self, request: ToolCallRequest) -> None:
        """Receive a tool call before execution starts."""

    def await_tool_confirmation(self, request: ToolCallRequest) -> ToolApprovalDecision:
        """Wait for a confirmation decision when a tool requires approval."""

    def on_tool_started(self, request: ToolCallRequest) -> None:
        """Receive a tool-start lifecycle event."""

    def on_tool_stream(
        self,
        request: ToolCallRequest,
        channel: str,
        content: str,
    ) -> None:
        """Receive streamed tool stdout/stderr content."""

    def on_tool_completed(self, request: ToolCallRequest, result: ToolResult) -> None:
        """Receive a successful or completed tool result."""

    def on_tool_failed(self, request: ToolCallRequest, result: ToolResult) -> None:
        """Receive a failed tool result."""


class NullRuntimeEventSink:
    """Provide a no-op runtime event sink for callers that do not need events."""

    def on_run_status(self, session_id: str, run_id: str, status: str) -> None:
        """Ignore a run status change."""

        _ = session_id
        _ = run_id
        _ = status

    def on_agent_inference(
        self,
        session_id: str,
        run_id: str,
        phase: str,
        outcome: str | None = None,
    ) -> None:
        """Ignore an agent inference event."""

        _ = session_id
        _ = run_id
        _ = phase
        _ = outcome

    def on_tool_call_requested(self, request: ToolCallRequest) -> None:
        """Ignore a tool call request."""

        _ = request

    def await_tool_confirmation(self, request: ToolCallRequest) -> ToolApprovalDecision:
        """Reject confirmation-required tools when no interactive sink exists."""

        _ = request
        return ToolApprovalDecision(approved=False, message="No confirmation handler is available.")

    def on_tool_started(self, request: ToolCallRequest) -> None:
        """Ignore a tool start event."""

        _ = request

    def on_tool_stream(self, request: ToolCallRequest, channel: str, content: str) -> None:
        """Ignore streamed tool output."""

        _ = request
        _ = channel
        _ = content

    def on_tool_completed(self, request: ToolCallRequest, result: ToolResult) -> None:
        """Ignore a tool completion event."""

        _ = request
        _ = result

    def on_tool_failed(self, request: ToolCallRequest, result: ToolResult) -> None:
        """Ignore a tool failure event."""

        _ = request
        _ = result


class AgentRuntime:
    """Coordinate model calls, tool execution, and response generation.

    The runtime follows a simple iterative loop:
    1. start a run
    2. save the user message
    3. call the model
    4. if tool calls are requested, execute them and feed results back
    5. repeat until the model returns a normal assistant response
    """

    def __init__(
        self,
        session_service: SessionService,
        run_service: RunService,
        model_gateway: ModelGateway,
        tool_registry: ToolRegistry,
        context_engineer: AgenticContextEngineer | None = None,
        memory_service: SimpleMemoryService | None = None,
        tool_call_policy: ToolCallPolicy | None = None,
        system_prompt: str | None = None,
        max_iterations: int = 8,
    ) -> None:
        """Store the runtime dependencies needed for one loop execution."""

        self._session_service = session_service
        self._run_service = run_service
        self._model_gateway = model_gateway
        self._tool_registry = tool_registry
        self._memory_service = memory_service
        self._context_engineer = context_engineer or AgenticContextEngineer(
            memory_service=memory_service,
        )
        self._tool_call_policy = tool_call_policy or AllowAllToolCallPolicy()
        self._system_prompt = system_prompt
        self._max_iterations = max_iterations

    def run_message(
        self,
        session_id: str,
        user_message: str,
        event_sink: RuntimeEventSink | None = None,
    ) -> AgentRunResult:
        """Run the iterative model/tool loop for one user message.

        The loop stops only when the model returns a normal assistant message
        without any function calls.
        """

        active_event_sink = event_sink or NullRuntimeEventSink()
        session = self._session_service.get_session(session_id)
        session_config = session.session_config
        run = self._run_service.start_run(session_id)
        self._session_service.save_message(session_id=session_id, role="user", content=user_message)
        if self._memory_service is not None and bool(session_config.get("enable_session_memory", True)):
            self._memory_service.capture_session_memory_from_user_message(
                session_id=session_id,
                content=user_message,
            )
        self._run_service.update_run_status(run.run_id, "running")
        active_event_sink.on_run_status(session_id, run.run_id, "running")

        conversation = self._build_conversation(session_id)
        tool_call_count = 0
        max_iterations = int(session_config.get("max_iterations", self._max_iterations))

        try:
            for _ in range(max_iterations):
                prepared_context = self._context_engineer.prepare_context(
                    session_id=session_id,
                    messages=conversation,
                    session_config=session_config,
                )
                active_event_sink.on_agent_inference(session_id, run.run_id, "start")
                model_response = self._model_gateway.complete_for_session(
                    session_config=session_config,
                    messages=prepared_context.messages,
                    tools=self._tool_registry.list_definitions(),
                    system_prompt=prepared_context.system_prompt or self._system_prompt,
                )
                inference_outcome = "tool_call" if model_response.tool_calls else "response"
                active_event_sink.on_agent_inference(
                    session_id,
                    run.run_id,
                    "done",
                    outcome=inference_outcome,
                )

                if not model_response.tool_calls:
                    assistant_text = model_response.content or ""
                    self._session_service.save_message(
                        session_id=session_id,
                        role="assistant",
                        content=assistant_text,
                    )
                    self._run_service.complete_run(run.run_id)
                    return AgentRunResult(
                        run_id=run.run_id,
                        session_id=session_id,
                        response_text=assistant_text,
                        tool_call_count=tool_call_count,
                        status="completed",
                    )

                self._run_service.update_run_status(run.run_id, "waiting")
                active_event_sink.on_run_status(session_id, run.run_id, "waiting")
                conversation.append(
                    ModelMessage(
                        role="assistant",
                        content=model_response.content or "",
                        tool_calls=model_response.tool_calls,
                    )
                )

                for tool_call in model_response.tool_calls:
                    tool_call_count += 1
                    tool_result = self._execute_tool_call(
                        session_id=session_id,
                        run_id=run.run_id,
                        model_response_content=model_response.content or "",
                        tool_call=tool_call,
                        event_sink=active_event_sink,
                    )
                    conversation.append(
                        ModelMessage(
                            role="tool",
                            name=tool_call.name,
                            tool_call_id=tool_call.id,
                            content=json.dumps(tool_result.to_dict(), ensure_ascii=True),
                        )
                    )

                self._run_service.update_run_status(run.run_id, "running")
                active_event_sink.on_run_status(session_id, run.run_id, "running")

            raise RuntimeError(
                f"Agent runtime exceeded the maximum iteration count of {max_iterations}."
            )
        except Exception:
            self._run_service.fail_run(run.run_id)
            raise

    def run_message_with_config(
        self,
        session_id: str,
        user_message: str,
        session_config: dict[str, object] | None,
        event_sink: RuntimeEventSink | None = None,
    ) -> AgentRunResult:
        """Update session config if provided, then run the message loop."""

        if session_config:
            self._session_service.update_session_config(session_id, session_config)
        return self.run_message(session_id, user_message, event_sink=event_sink)

    def _build_conversation(self, session_id: str) -> list[ModelMessage]:
        """Build model-facing conversation messages from stored session history."""

        messages = self._session_service.list_messages(session_id)
        return [self._message_record_to_model_message(message) for message in messages]

    def _message_record_to_model_message(self, message: MessageRecord) -> ModelMessage:
        """Convert one stored message record into a model-facing message."""

        return ModelMessage(role=message.role, content=message.content)

    def _execute_tool_call(
        self,
        session_id: str,
        run_id: str,
        model_response_content: str,
        tool_call: RequestedToolCall,
        event_sink: RuntimeEventSink,
    ) -> ToolResult:
        """Execute one registered tool and normalize unexpected failures.

        The tool registry usually returns structured results already, but this
        wrapper ensures the runtime can continue even if a tool raises.
        """

        tool_name = tool_call.name
        payload = tool_call.arguments
        tool_definition = self._tool_registry.get_definition(tool_name)
        policy_decision = self._tool_call_policy.evaluate(
            tool_name=tool_name,
            arguments=payload,
            tool_definition=tool_definition,
        )
        confirmation_options = list(policy_decision.confirmation_options)
        if policy_decision.requires_confirmation and not confirmation_options:
            confirmation_options = ["approve", "reject"]
        request = ToolCallRequest(
            run_id=run_id,
            session_id=session_id,
            tool_call_id=tool_call.id,
            tool_name=tool_name,
            arguments=payload,
            agent_message=model_response_content or None,
            requires_confirmation=policy_decision.requires_confirmation,
            confirmation_options=confirmation_options,
            stream_id=f"stream_{tool_call.id}",
        )
        event_sink.on_tool_call_requested(request)

        if policy_decision.requires_confirmation:
            self._run_service.update_run_status(run_id, "waiting_instruction")
            event_sink.on_run_status(session_id, run_id, "waiting_instruction")
            decision = event_sink.await_tool_confirmation(request)
            if not decision.approved:
                rejected_result = ToolResult(
                    tool_name=tool_name,
                    success=False,
                    error=decision.message or "Tool execution was not approved.",
                )
                event_sink.on_tool_failed(request, rejected_result)
                return rejected_result

        event_sink.on_tool_started(request)
        try:
            tool_result = self._tool_registry.call(
                tool_name,
                payload,
                context=ToolExecutionContext(
                    tool_call_id=tool_call.id,
                    stream_id=request.stream_id,
                    emit_stream=lambda channel, content: event_sink.on_tool_stream(
                        request,
                        channel,
                        content,
                    ),
                ),
            )
            if tool_result.success:
                event_sink.on_tool_completed(request, tool_result)
            else:
                event_sink.on_tool_failed(request, tool_result)
            return tool_result
        except Exception as exc:  # noqa: BLE001
            failure = ToolResult(
                tool_name=tool_name,
                success=False,
                error=str(exc),
            )
            event_sink.on_tool_failed(request, failure)
            return failure
