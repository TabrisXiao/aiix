"""Agent runtime for the aiix prototype."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Protocol
from uuid import uuid4

from aiix.domain.inference import (
    CanonicalMessage,
    CanonicalToolCall,
    InformationMetadata,
    InferenceOrigin,
    InferenceTarget,
)
from aiix.orchestration.run_service import RunService
from aiix.orchestration.session_service import SessionService
from aiix.domain.protocol import utc_now_iso
from aiix.domain.models import MessageRecord
from aiix.runtime.agentic_context_engineering import AgenticContextEngineer
from aiix.runtime.cancellation import CancellationToken, RunCancelled
from aiix.runtime.memory import SimpleMemoryService
from aiix.runtime.model_gateway import ModelGateway, RequestedToolCall
from aiix.runtime.tool_gateway import LocalToolGateway, ToolExecRequest, ToolGateway
from aiix.runtime.tool_policy import AllowAllToolCallPolicy, ToolCallPolicy
from aiix.runtime.tool_registry import ToolDefinition, ToolRegistry, ToolResult
from aiix.runtime.usage_cost_plugin import UsageSnapshot
from aiix.unit import AiixUnit


@dataclass(slots=True)
class AgentRunResult:
    """Summarize the result of one agent runtime loop."""

    run_id: str
    session_id: str
    agent_id: str
    response_text: str
    tool_call_count: int
    status: str
    session_metadata: dict[str, object] = field(default_factory=dict)


@dataclass(slots=True)
class ToolCallRequest:
    """Describe one tool call before execution starts."""

    run_id: str
    session_id: str
    agent_id: str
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

    def on_run_status(
        self, session_id: str, agent_id: str, run_id: str, status: str
    ) -> None:
        """Receive one run status transition."""

    def on_agent_inference(
        self,
        session_id: str,
        agent_id: str,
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

    def on_subagent_started(self, info: "SubagentEventInfo") -> None:
        """Receive notice that a delegated subagent run has started."""

    def on_subagent_completed(self, info: "SubagentEventInfo") -> None:
        """Receive notice that a delegated subagent run completed."""

    def on_subagent_failed(self, info: "SubagentEventInfo") -> None:
        """Receive notice that a delegated subagent run failed."""


@dataclass(slots=True)
class SubagentEventInfo:
    """Describe one delegated subagent run for observability events.

    The delegated agent reuses `AgentRuntime` inside the parent session. Its
    normal lifecycle events carry `subagent_agent_id`; these bracket events tie
    that nested run back to the delegating tool call.
    """

    parent_session_id: str
    parent_run_id: str
    parent_tool_call_id: str
    subagent_agent_id: str
    subagent_type: str
    task_name: str | None = None
    task: str | None = None
    tool_calls: int = 0
    reference_count: int = 0
    confidence: float = 0.0
    error: str | None = None


class NullRuntimeEventSink:
    """Provide a no-op runtime event sink for callers that do not need events."""

    def on_run_status(
        self, session_id: str, agent_id: str, run_id: str, status: str
    ) -> None:
        """Ignore a run status change."""

        _ = session_id
        _ = agent_id
        _ = run_id
        _ = status

    def on_agent_inference(
        self,
        session_id: str,
        agent_id: str,
        run_id: str,
        phase: str,
        outcome: str | None = None,
    ) -> None:
        """Ignore an agent inference event."""

        _ = session_id
        _ = agent_id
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

    def on_subagent_started(self, info: "SubagentEventInfo") -> None:
        """Ignore a subagent start event."""

        _ = info

    def on_subagent_completed(self, info: "SubagentEventInfo") -> None:
        """Ignore a subagent completion event."""

        _ = info

    def on_subagent_failed(self, info: "SubagentEventInfo") -> None:
        """Ignore a subagent failure event."""

        _ = info


class AgentRuntime(AiixUnit):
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
        tool_gateway: ToolGateway | None = None,
        system_prompt: str | None = None,
        max_iterations: int = 8,
    ) -> None:
        """Store the runtime dependencies needed for one loop execution.

        `tool_registry` supplies the tool *definitions* advertised to the model.
        Tool *execution* goes through `tool_gateway`; when none is given it
        defaults to a `LocalToolGateway` over the same registry, so a runtime built
        without an orchestrator still executes tools directly (tests, scripts).
        """

        super().__init__()
        self._session_service = session_service
        self._run_service = run_service
        self._model_gateway = model_gateway
        self._tool_registry = tool_registry
        self._tool_gateway = tool_gateway or LocalToolGateway(tool_registry)
        self._memory_service = memory_service
        self._context_engineer = context_engineer or AgenticContextEngineer(
            memory_service=memory_service,
        )
        self._tool_call_policy = tool_call_policy or AllowAllToolCallPolicy()
        self._system_prompt = system_prompt
        self._max_iterations = max_iterations
        self.start()

    def list_tool_definitions(self) -> list[ToolDefinition]:
        """Return the exact tool surface advertised by this runtime."""

        return self._tool_registry.list_definitions()

    def run_message(
        self,
        session_id: str,
        user_message: str,
        agent_id: str | None = None,
        event_sink: RuntimeEventSink | None = None,
        cancellation: CancellationToken | None = None,
        request_id: str | None = None,
    ) -> AgentRunResult:
        """Run the iterative model/tool loop for one user message.

        `request_id` is the originating gateway request; it is threaded onto each
        tool-exec request so the orchestrator can correlate streamed tool output
        (and nested subagent activity) back to this run.

        The loop stops when the model returns a normal assistant message without
        any function calls, or earlier if `cancellation` is signalled. Cancellation
        is cooperative: the loop only checks the token at safe checkpoints between
        a model call and a tool call, so storage never stops mid-write.
        """

        if self.check_status().status.value != "Good":
            raise RuntimeError("Agent runtime is not started.")
        active_event_sink = event_sink or NullRuntimeEventSink()
        session = self._session_service.get_session(session_id)
        active_agent = self._session_service.get_agent(session_id, agent_id)
        resolved_agent_id = active_agent.agent_id
        session_config = dict(active_agent.config)
        session_config.update(
            {
                "model": active_agent.model,
                "adapter_type": active_agent.adapter_type,
                "credential_name": active_agent.credential_name,
            }
        )
        run = self._run_service.start_run(session_id, agent_id=resolved_agent_id)
        user_record = self._session_service.save_message(
            session_id=session_id,
            agent_id=resolved_agent_id,
            role="user",
            content=user_message,
        )
        if self._memory_service is not None and bool(session_config.get("enable_session_memory", True)):
            self._memory_service.capture_session_memory_from_user_message(
                session_id=session_id,
                content=user_message,
            )
        self._run_service.update_run_status(run.run_id, "running")
        active_event_sink.on_run_status(
            session_id, resolved_agent_id, run.run_id, "running"
        )

        conversation = self._build_conversation(session_id, resolved_agent_id)
        if active_agent.appended_message:
            conversation.append(
                CanonicalMessage(
                    sys=InformationMetadata(
                        info_id=f"info_{uuid4().hex[:12]}",
                        parent_id=user_record.sys.info_id,
                    ),
                    role="user",
                    content=active_agent.appended_message,
                )
            )
        tool_call_count = 0
        max_iterations = int(session_config.get("max_iterations", self._max_iterations))
        usage_snapshots: list[UsageSnapshot] = []

        try:
            for _ in range(max_iterations):
                self._raise_if_cancelled(cancellation)
                canonical_context = self._context_engineer.prepare_context(
                    origin=InferenceOrigin(
                        session_id=session_id,
                        agent_id=resolved_agent_id,
                        agent_type=active_agent.agent_type,
                        workspace=active_agent.workspace,
                        parent_agent_id=active_agent.parent_agent_id,
                    ),
                    target=InferenceTarget(
                        model=active_agent.model,
                        adapter_type=active_agent.adapter_type,
                        credential_name=active_agent.credential_name,
                    ),
                    messages=conversation,
                    tools=self._tool_registry.list_definitions(),
                    session_config=session_config,
                    fallback_system_prompt=self._system_prompt,
                )
                active_event_sink.on_agent_inference(
                    session_id, resolved_agent_id, run.run_id, "start"
                )
                model_response = self._model_gateway.complete_context(canonical_context)
                if model_response.usage is not None:
                    usage_snapshots.append(model_response.usage)
                inference_outcome = "tool_call" if model_response.tool_calls else "response"
                active_event_sink.on_agent_inference(
                    session_id,
                    resolved_agent_id,
                    run.run_id,
                    "done",
                    outcome=inference_outcome,
                )

                # Honor a stop that arrived while the (possibly slow) model call
                # was in flight, before committing to either finalizing or tools.
                self._raise_if_cancelled(cancellation)

                if not model_response.tool_calls:
                    assistant_text = model_response.content or ""
                    self._session_service.save_message(
                        session_id=session_id,
                        agent_id=resolved_agent_id,
                        role="assistant",
                        content=assistant_text,
                        parent_id=(
                            conversation[-1].sys.info_id if conversation else None
                        ),
                    )
                    self._run_service.complete_run(run.run_id)
                    active_event_sink.on_run_status(
                        session_id, resolved_agent_id, run.run_id, "completed"
                    )
                    updated_metadata = self._update_conversation_status(
                        session_id=session_id,
                        agent_id=resolved_agent_id,
                        run_id=run.run_id,
                        run_status="completed",
                        session_config=session_config,
                        usage_snapshots=usage_snapshots,
                        tool_call_count=tool_call_count,
                    )
                    return AgentRunResult(
                        run_id=run.run_id,
                        session_id=session_id,
                        agent_id=resolved_agent_id,
                        response_text=assistant_text,
                        tool_call_count=tool_call_count,
                        status="completed",
                        session_metadata=updated_metadata,
                    )

                self._raise_if_cancelled(cancellation)
                self._run_service.update_run_status(run.run_id, "waiting")
                active_event_sink.on_run_status(
                    session_id, resolved_agent_id, run.run_id, "waiting"
                )
                normalized_tool_calls = [
                    RequestedToolCall(
                        id=f"info_{uuid4().hex[:12]}",
                        name=tool_call.name,
                        arguments=dict(tool_call.arguments),
                    )
                    for tool_call in model_response.tool_calls
                ]
                assistant_info_id = f"info_{uuid4().hex[:12]}"
                assistant_tool_message = CanonicalMessage(
                    sys=InformationMetadata(
                        info_id=assistant_info_id,
                        parent_id=(
                            conversation[-1].sys.info_id if conversation else None
                        ),
                    ),
                    role="assistant",
                    content=model_response.content or "",
                    tool_calls=tuple(
                        CanonicalToolCall(
                            sys=InformationMetadata(
                                info_id=tool_call.id,
                                parent_id=assistant_info_id,
                            ),
                            name=tool_call.name,
                            arguments=tool_call.arguments,
                        )
                        for tool_call in normalized_tool_calls
                    ),
                )
                conversation.append(assistant_tool_message)
                persisted_tool_turn: list[dict[str, object]] = [
                    {
                        "role": assistant_tool_message.role,
                        "content": assistant_tool_message.content,
                        "info_id": assistant_tool_message.sys.info_id,
                        "parent_id": assistant_tool_message.sys.parent_id,
                        "tool_calls": [
                            self._requested_tool_call_to_dict(
                                tool_call,
                                assistant_info_id,
                            )
                            for tool_call in assistant_tool_message.tool_calls
                        ],
                    }
                ]

                for tool_call in normalized_tool_calls:
                    self._raise_if_cancelled(cancellation)
                    tool_call_count += 1
                    tool_result = self._execute_tool_call(
                        session_id=session_id,
                        agent_id=resolved_agent_id,
                        workspace=active_agent.workspace,
                        run_id=run.run_id,
                        model_response_content=model_response.content or "",
                        tool_call=tool_call,
                        event_sink=active_event_sink,
                        session_config=session_config,
                        cancellation=cancellation,
                        request_id=request_id,
                    )
                    serialized_tool_result = json.dumps(
                        tool_result.to_dict(),
                        ensure_ascii=True,
                    )
                    tool_message = CanonicalMessage(
                        sys=InformationMetadata(
                            info_id=f"info_{uuid4().hex[:12]}",
                            parent_id=tool_call.id,
                        ),
                        role="tool",
                        name=tool_call.name,
                        content=serialized_tool_result,
                    )
                    conversation.append(tool_message)
                    persisted_tool_turn.append(
                        {
                            "role": tool_message.role,
                            "content": tool_message.content,
                            "name": tool_message.name,
                            "info_id": tool_message.sys.info_id,
                            "parent_id": tool_message.sys.parent_id,
                        }
                    )

                self._session_service.save_messages(
                    session_id=session_id,
                    messages=persisted_tool_turn,
                    agent_id=resolved_agent_id,
                )

                self._run_service.update_run_status(run.run_id, "running")
                active_event_sink.on_run_status(
                    session_id, resolved_agent_id, run.run_id, "running"
                )

            raise RuntimeError(
                f"Agent runtime exceeded the maximum iteration count of {max_iterations}."
            )
        except RunCancelled:
            self._run_service.interrupt_run(run.run_id)
            active_event_sink.on_run_status(
                session_id, resolved_agent_id, run.run_id, "interrupted"
            )
            updated_metadata = self._update_conversation_status(
                session_id=session_id,
                agent_id=resolved_agent_id,
                run_id=run.run_id,
                run_status="interrupted",
                session_config=session_config,
                usage_snapshots=usage_snapshots,
                tool_call_count=tool_call_count,
            )
            return AgentRunResult(
                run_id=run.run_id,
                session_id=session_id,
                agent_id=resolved_agent_id,
                response_text="",
                tool_call_count=tool_call_count,
                status="interrupted",
                session_metadata=updated_metadata,
            )
        except Exception:
            self._run_service.fail_run(run.run_id)
            active_event_sink.on_run_status(
                session_id, resolved_agent_id, run.run_id, "failed"
            )
            self._update_conversation_status(
                session_id=session_id,
                agent_id=resolved_agent_id,
                run_id=run.run_id,
                run_status="failed",
                session_config=session_config,
                usage_snapshots=usage_snapshots,
                tool_call_count=tool_call_count,
            )
            raise

    @staticmethod
    def _raise_if_cancelled(cancellation: CancellationToken | None) -> None:
        """Abort the run loop at a safe checkpoint when cancellation is requested."""

        if cancellation is not None and cancellation.is_cancelled():
            raise RunCancelled()

    def _build_conversation(
        self,
        session_id: str,
        agent_id: str,
    ) -> list[CanonicalMessage]:
        """Build model-facing conversation messages for one session agent."""

        messages = self._session_service.list_messages(session_id, agent_id)
        return [self._message_record_to_model_message(message) for message in messages]

    def _message_record_to_model_message(self, message: MessageRecord) -> CanonicalMessage:
        """Convert one stored message into the canonical context shape."""

        return CanonicalMessage(
            sys=message.sys,
            role=message.role,
            content=message.content,
            name=message.name,
            tool_calls=tuple(
                CanonicalToolCall(
                    sys=InformationMetadata(
                        info_id=str(tool_call.get("sys", {}).get("info_id", "")),
                        parent_id=(
                            str(tool_call.get("sys", {}).get("parent_id"))
                            if tool_call.get("sys", {}).get("parent_id") is not None
                            else None
                        ),
                    ),
                    name=str(tool_call.get("name", "")),
                    arguments=(
                        dict(tool_call.get("arguments", {}))
                        if isinstance(tool_call.get("arguments"), dict)
                        else {}
                    ),
                )
                for tool_call in message.tool_calls
            ),
        )

    @staticmethod
    def _requested_tool_call_to_dict(
        tool_call: CanonicalToolCall,
        parent_id: str,
    ) -> dict[str, object]:
        """Convert one canonical tool request into persisted fields."""

        return {
            "sys": {
                "info_id": tool_call.sys.info_id,
                "parent_id": parent_id,
            },
            "name": tool_call.name,
            "arguments": dict(tool_call.arguments),
        }

    def _execute_tool_call(
        self,
        session_id: str,
        agent_id: str,
        workspace: str,
        run_id: str,
        model_response_content: str,
        tool_call: RequestedToolCall,
        event_sink: RuntimeEventSink,
        session_config: dict[str, object] | None = None,
        cancellation: CancellationToken | None = None,
        request_id: str | None = None,
    ) -> ToolResult:
        """Request execution of one tool through the gateway and normalize failures.

        Under inversion the runtime does not run the tool itself: it emits the
        lifecycle events, then hands the call to `self._tool_gateway`, which routes
        it to the orchestration layer (or runs it locally when standalone). The
        wrapper still guarantees the runtime can continue even if execution raises.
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
            agent_id=agent_id,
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
        exec_request = ToolExecRequest(
            tool_call_id=tool_call.id,
            tool_name=tool_name,
            arguments=payload,
            session_id=session_id,
            agent_id=agent_id,
            run_id=run_id,
            workspace=workspace,
            stream_id=request.stream_id,
            request_id=request_id,
        )
        try:
            tool_result = self._tool_gateway.execute(
                exec_request,
                event_sink=event_sink,
                session_config=session_config,
                cancellation=cancellation,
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

    def _update_conversation_status(
        self,
        session_id: str,
        agent_id: str,
        run_id: str,
        run_status: str,
        session_config: dict[str, object],
        usage_snapshots: list[UsageSnapshot],
        tool_call_count: int,
    ):
        """Persist the latest conversation cost/status summary on the session.

        This keeps the session metadata ready for UI inspection without forcing
        the UI to reconstruct usage totals from raw run history.
        """

        agent = self._session_service.get_agent(session_id, agent_id)
        existing_metadata = dict(agent.metadata)
        existing_status = existing_metadata.get("conversation_status", {})
        if not isinstance(existing_status, dict):
            existing_status = {}

        run_input_tokens = sum(snapshot.input_tokens for snapshot in usage_snapshots)
        run_cached_input_tokens = sum(snapshot.cached_input_tokens for snapshot in usage_snapshots)
        run_output_tokens = sum(snapshot.output_tokens for snapshot in usage_snapshots)
        run_total_tokens = sum(snapshot.total_tokens for snapshot in usage_snapshots)
        run_estimated_cost_usd = sum(snapshot.estimated_cost_usd for snapshot in usage_snapshots)
        run_model_call_count = len(usage_snapshots)

        previous_total_calls = self._coerce_int(existing_status.get("total_model_calls"))
        previous_input_tokens = self._coerce_int(existing_status.get("total_input_tokens"))
        previous_cached_input_tokens = self._coerce_int(
            existing_status.get("total_cached_input_tokens")
        )
        previous_output_tokens = self._coerce_int(existing_status.get("total_output_tokens"))
        previous_total_tokens = self._coerce_int(existing_status.get("total_tokens"))
        previous_estimated_cost = self._coerce_float(existing_status.get("estimated_cost_usd"))

        model = self._resolve_status_model_name(session_config, usage_snapshots)
        provider = (
            usage_snapshots[-1].provider
            if usage_snapshots
            else ("anthropic" if model.startswith("claude-") else "openai")
        )

        existing_metadata["conversation_status"] = {
            "provider": provider,
            "model": model,
            "total_model_calls": previous_total_calls + run_model_call_count,
            "total_input_tokens": previous_input_tokens + run_input_tokens,
            "total_cached_input_tokens": previous_cached_input_tokens + run_cached_input_tokens,
            "total_output_tokens": previous_output_tokens + run_output_tokens,
            "total_tokens": previous_total_tokens + run_total_tokens,
            "estimated_cost_usd": round(previous_estimated_cost + run_estimated_cost_usd, 8),
            "last_run_id": run_id,
            "last_run_status": run_status,
            "last_run_model_calls": run_model_call_count,
            "last_run_tool_calls": tool_call_count,
            "last_run_input_tokens": run_input_tokens,
            "last_run_cached_input_tokens": run_cached_input_tokens,
            "last_run_output_tokens": run_output_tokens,
            "last_run_total_tokens": run_total_tokens,
            "last_run_estimated_cost_usd": round(run_estimated_cost_usd, 8),
            "updated_at": utc_now_iso(),
        }
        updated_agent = self._session_service.update_agent_metadata(
            session_id=session_id,
            agent_id=agent_id,
            metadata=existing_metadata,
            merge=False,
        )
        return dict(updated_agent.metadata)

    def _resolve_status_model_name(
        self,
        session_config: dict[str, object],
        usage_snapshots: list[UsageSnapshot],
    ) -> str:
        """Return the model name that should be shown in session status."""

        if usage_snapshots:
            return usage_snapshots[-1].model
        configured_model = session_config.get("model", "")
        return str(configured_model).strip()

    def _coerce_int(self, value: object) -> int:
        """Convert a previously stored numeric status value into an integer."""

        try:
            resolved_value = int(value) if value is not None else 0
        except (TypeError, ValueError):
            return 0
        return max(resolved_value, 0)

    def _coerce_float(self, value: object) -> float:
        """Convert a previously stored numeric status value into a float."""

        try:
            resolved_value = float(value) if value is not None else 0.0
        except (TypeError, ValueError):
            return 0.0
        return max(resolved_value, 0.0)
