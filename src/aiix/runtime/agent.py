"""Agent runtime for the aiix prototype."""

from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any, Callable, Protocol
from uuid import uuid4

from aiix.config.agent_areas import AgentAreaRegistry, select_area_tools
from aiix.config.models import ModelCatalog
from aiix.domain.inference import (
    CanonicalMessage,
    CanonicalToolCall,
    InformationMetadata,
    InferenceOrigin,
    InferenceTarget,
)
from aiix.orchestration.session_service import SessionService
from aiix.domain.protocol import new_message_id, utc_now_iso
from aiix.domain.models import MessageRecord
from aiix.runtime.agentic_context_engineering import AgenticContextEngineer
from aiix.runtime.cancellation import CancellationToken, RunCancelled
from aiix.runtime.iteration_limit import (
    REQUEST_MORE_ITERATIONS_DEFINITION,
    REQUEST_MORE_ITERATIONS_NAME,
    IterationLimitReport,
    ToolTraceEntry,
    build_iteration_limit_report,
    iteration_self_check_prompt,
)
from aiix.runtime.context_compaction import (
    CONVERSATION_STAGES,
    CompactionRequest,
    CompactionResult,
    CompactionStage,
    ContextCompactor,
)
from aiix.runtime.memory import SimpleMemoryService
from aiix.runtime.memory_tools import MEMORY_TOOL_GROUP
from aiix.runtime.model_gateway import ModelGateway, ModelMessage, RequestedToolCall
from aiix.runtime.runtime_modules import AgentRuntimeModule
from aiix.runtime.runtime_object import RuntimeInstruction
from aiix.orchestration.ports import read_package
from aiix.domain.context_graph import CompactionNode, ContextGraph, compaction_node_id
from aiix.domain.context_snapshot import ContextSnapshot
from aiix.runtime.agent_update import AgentUpdateType
from aiix.runtime.runtime_request import (
    TERMINAL_REQUEST_STATUSES,
    RequestResponse,
    RuntimeRequestController,
)
from aiix.runtime.tool_gateway import ToolExecRequest, ToolGateway
from aiix.runtime.tool_policy import (
    AllowAllToolCallPolicy,
    ToolCallPolicy,
    ToolCallPolicyDecision,
)
from aiix.runtime.tool_registry import ToolDefinition, ToolRegistry, ToolResult
from aiix.runtime.usage_cost_plugin import UsageSnapshot
from aiix.unit import AiixUnit

if TYPE_CHECKING:
    from aiix.runtime.topic_context import TopicContextFrame


@dataclass(slots=True)
class AgentRunResult:
    """Summarize the result of one agent runtime loop."""

    turn_signature: str
    session_id: str
    runtime_id: str
    response_text: str
    tool_call_count: int
    status: str
    session_metadata: dict[str, object] = field(default_factory=dict)
    after_yield: tuple[Callable[[], None], ...] = field(default_factory=tuple, repr=False)
    # Set when `status == "iteration_limit"`: the evidence the turn ended with.
    iteration_limit: "IterationLimitReport | None" = None


@dataclass(slots=True)
class ToolCallRequest:
    """Describe one tool call before execution starts."""

    turn_signature: str
    session_id: str
    runtime_id: str
    signature: str
    tool_name: str
    arguments: dict[str, object] = field(default_factory=dict)
    requires_confirmation: bool = False
    confirmation_options: list[str] = field(default_factory=list)
    stream_id: str | None = None


@dataclass(slots=True)
class ToolApprovalDecision:
    """Represent one UI-side decision for a confirmation-required tool call."""

    approved: bool
    rejection_reason: str | None = None


class RuntimeEventSink(Protocol):
    """Define the events the runtime may emit while handling one run."""

    def on_run_status(
        self, session_id: str, runtime_id: str, turn_signature: str, status: str
    ) -> None:
        """Receive one run status transition."""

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
        """Receive one agent inference lifecycle event.

        On `done`, `context_tokens` is the provider-reported prompt size of the call
        and `context_window` the model's limit, when known.
        """

    def on_memory_integration(
        self,
        session_id: str,
        runtime_id: str,
        turn_signature: str,
        status: str,
        lessons: int = 0,
        stored: int = 0,
    ) -> None:
        """Receive one memory integration progress event."""

    def on_agent_message(
        self,
        session_id: str,
        runtime_id: str,
        turn_signature: str,
        info_id: str,
        content: str,
    ) -> None:
        """Receive assistant content that precedes a tool request."""

    def on_tool_call_requested(self, request: ToolCallRequest) -> None:
        """Receive a tool call before execution starts."""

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

    def on_shell_job_started(self, session_id: str, signature: str) -> None:
        """Receive notice that a detached shell job was admitted."""

    def on_subagent_started(self, info: "SubagentEventInfo") -> None:
        """Receive notice that a delegated subagent run has started."""

    def on_subagent_completed(self, info: "SubagentEventInfo") -> None:
        """Receive notice that a delegated subagent run completed."""

    def on_subagent_yielded(self, info: "SubagentEventInfo") -> None:
        """Receive notice that a delegated subagent explicitly yielded."""

    def on_subagent_iteration_limit(self, info: "SubagentEventInfo") -> None:
        """Receive notice that a delegated subagent stopped at its iteration limit."""

    def on_subagent_failed(self, info: "SubagentEventInfo") -> None:
        """Receive notice that a delegated subagent run failed."""


@dataclass(slots=True)
class SubagentEventInfo:
    """Describe one delegated subagent run for observability events.

    The delegated agent reuses `AgentRuntime` inside the parent session. Its
    normal lifecycle events carry `subagent_runtime_id`; these bracket events tie
    that nested run back to the delegating tool call.
    """

    parent_session_id: str
    parent_signature: str
    parent_tool_signature: str
    subagent_area: str
    subagent_runtime_id: str
    task_name: str | None = None
    task: str | None = None
    tool_calls: int = 0
    reference_count: int = 0
    confidence: float = 0.0
    error: str | None = None
    summary: str | None = None
    handoff_job_signatures: tuple[str, ...] = ()
    # Iteration-limit events: whether the child stopped because it looked stuck.
    looks_stuck: bool = False


class NullRuntimeEventSink:
    """Provide a no-op runtime event sink for callers that do not need events."""

    def on_run_status(
        self, session_id: str, runtime_id: str, turn_signature: str, status: str
    ) -> None:
        """Ignore a run status change."""

        _ = session_id
        _ = runtime_id
        _ = turn_signature
        _ = status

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
        """Ignore an agent inference event."""

        _ = session_id
        _ = runtime_id
        _ = turn_signature
        _ = phase
        _ = outcome

    def on_agent_message(
        self,
        session_id: str,
        runtime_id: str,
        turn_signature: str,
        info_id: str,
        content: str,
    ) -> None:
        """Ignore assistant content emitted before a tool request."""

        _ = (session_id, runtime_id, turn_signature, info_id, content)

    def on_memory_integration(
        self,
        session_id: str,
        runtime_id: str,
        turn_signature: str,
        status: str,
        lessons: int = 0,
        stored: int = 0,
    ) -> None:
        """Ignore a memory integration progress event."""

        _ = (session_id, runtime_id, turn_signature, status, lessons, stored)

    def on_tool_call_requested(self, request: ToolCallRequest) -> None:
        """Ignore a tool call request."""

        _ = request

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

    def on_shell_job_started(self, session_id: str, signature: str) -> None:
        """Ignore a detached shell-job start event."""

        _ = (session_id, signature)

    def on_subagent_started(self, info: "SubagentEventInfo") -> None:
        """Ignore a subagent start event."""

        _ = info

    def on_subagent_completed(self, info: "SubagentEventInfo") -> None:
        """Ignore a subagent completion event."""

        _ = info

    def on_subagent_yielded(self, info: "SubagentEventInfo") -> None:
        """Ignore a subagent yield event."""

        _ = info

    def on_subagent_iteration_limit(self, info: "SubagentEventInfo") -> None:
        """Ignore a subagent iteration-limit event."""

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
        model_gateway: ModelGateway,
        tool_registry: ToolRegistry,
        tool_gateway: ToolGateway,
        context_engineer: AgenticContextEngineer | None = None,
        memory_service: SimpleMemoryService | None = None,
        tool_call_policy: ToolCallPolicy | None = None,
        system_prompt: str | None = None,
        max_iterations: int = 8,
        area_registry: AgentAreaRegistry | None = None,
        turn_observer: Callable[[str, str, int], None] | None = None,
        before_inference: Callable[[str, str, Callable[..., None]], None] | None = None,
        model_catalog: ModelCatalog | None = None,
        context_compactor: ContextCompactor | None = None,
    ) -> None:
        """Store the runtime dependencies needed for one loop execution.

        `tool_registry` supplies the tool *definitions* advertised to the model.
        Tool *execution* always goes through the required `tool_gateway`.

        `turn_observer(session_id, runtime_id, start_index)` is told about each
        completed turn, with the transcript index where the turn began. It must
        not block; its failures never affect the turn.

        `before_inference(session_id, runtime_id, report)` runs before every model
        call, after queued instructions are applied. It may block briefly; its
        failures never affect the turn. `report(status, lessons=0, stored=0)` tells
        the frontend about memory integration it performs.

        `model_catalog` supplies each model's context window for the context-usage
        display and the context size limit; without it the usage is still reported,
        just without a limit.

        `context_compactor` enforces the context size limit before every model call.
        """

        super().__init__()
        self._session_service = session_service
        self._model_gateway = model_gateway
        self._tool_registry = tool_registry
        self._tool_gateway = tool_gateway
        self._memory_service = memory_service
        self._context_engineer = context_engineer or AgenticContextEngineer(
            memory_service=memory_service,
        )
        self._tool_call_policy = tool_call_policy or AllowAllToolCallPolicy()
        self._system_prompt = system_prompt
        self._max_iterations = max_iterations
        self._area_registry = area_registry or AgentAreaRegistry()
        self._turn_observer = turn_observer
        self._before_inference = before_inference
        self._model_catalog = model_catalog
        self._context_compactor = context_compactor or ContextCompactor()
        self.start()

    def _run_before_inference(
        self,
        session_id: str,
        runtime_id: str,
        turn_signature: str,
        event_sink: RuntimeEventSink,
    ) -> None:
        if self._before_inference is None:
            return

        def report(status: str, lessons: int = 0, stored: int = 0) -> None:
            try:
                event_sink.on_memory_integration(
                    session_id, runtime_id, turn_signature, status, lessons, stored
                )
            except Exception:  # noqa: BLE001 - presentation never fails the hook
                pass

        try:
            self._before_inference(session_id, runtime_id, report)
        except Exception:  # noqa: BLE001 - a hook never fails the turn
            pass

    def _notify_turn_finished(
        self,
        session_id: str,
        runtime_id: str,
        start_index: int,
    ) -> None:
        if self._turn_observer is None:
            return
        try:
            self._turn_observer(session_id, runtime_id, start_index)
        except Exception:  # noqa: BLE001 - an observer never fails the turn
            pass

    def list_tool_definitions(
        self,
        agent_area: str | None = None,
        *,
        memory_enabled: bool = True,
    ) -> list[ToolDefinition]:
        """Return the exact tool surface advertised by this runtime.

        A session with memory turned off is not shown the memory tools.
        """

        # The budget request belongs to the self-check at the iteration limit, never
        # to an ordinary inference.
        definitions = [
            definition
            for definition in self._tool_registry.list_definitions()
            if definition.name != REQUEST_MORE_ITERATIONS_NAME
        ]
        if not memory_enabled:
            definitions = [
                definition
                for definition in definitions
                if definition.tool_group != MEMORY_TOOL_GROUP
            ]
        if not agent_area:
            return definitions
        return select_area_tools(
            definitions, self._area_registry.get_area(agent_area)
        )

    def run_message(
        self,
        session_id: str,
        user_message: str | None = None,
        event_sink: RuntimeEventSink | None = None,
        cancellation: CancellationToken | None = None,
        frontend_signature: str | None = None,
        runtime_id: str | None = None,
        turn_signature: str | None = None,
        instruction_source: Callable[[], tuple[RuntimeInstruction, ...]] | None = None,
        instruction_applied: Callable[[RuntimeInstruction], None] | None = None,
        instruction_rejected: Callable[[RuntimeInstruction], None] | None = None,
        receiver_update_data_type: object | None = None,
        request_controller: RuntimeRequestController | None = None,
        conduit: Any = None,
        input_role: str = "user",
        input_origin: str = "user",
        input_info_id: str | None = None,
        allow_budget_request: bool = True,
    ) -> AgentRunResult:
        """Run the iterative model/tool loop for one trusted session input.

        `frontend_signature` identifies the originating frontend lifecycle. It is
        threaded onto each
        tool-exec request so the orchestrator can correlate streamed tool output
        (and nested subagent activity) back to this run.

        The loop stops when the model returns a normal assistant message without
        any function calls, or earlier if `cancellation` is signalled. Cancellation
        is cooperative: the loop only checks the token at safe checkpoints between
        a model call and a tool call, so storage never stops mid-write.

        Reaching `max_iterations` is not a failure (see `iteration_limit`). A
        subagent whose evidence looks stuck ends as `iteration_limit` so its parent
        takes over. Otherwise one self-check inference lets the agent finish or call
        `request_more_iterations`, which the user approves or rejects. Pass
        `allow_budget_request=False` for a run whose prompts cannot reach the user
        (a quarantined child); it then ends at its limit.
        """

        if not self.started:
            raise RuntimeError("Agent runtime is not started.")
        if not runtime_id:
            raise ValueError("Agent turns require an orchestrator-assigned runtime_id.")
        if not turn_signature:
            raise ValueError("Agent turns require a caller-generated turn signature.")
        active_event_sink = event_sink or NullRuntimeEventSink()
        session = self._session_service.get_session(session_id)
        active_agent = self._session_service.get_agent(session_id, runtime_id)
        resolved_runtime_id = active_agent.runtime_id
        session_config = dict(active_agent.config)
        session_config.update(
            {
                "model": active_agent.model,
                "adapter_type": active_agent.adapter_type,
                "credential_name": active_agent.credential_name,
            }
        )
        if input_role not in {"agent", "user"}:
            raise ValueError(f"Unsupported agent input role: {input_role}")
        # The transcript is append-only, so this turn is everything from here on.
        turn_start_index = len(active_agent.messages)
        # A turn may start with no message of its own: a runtime woken because its
        # inbox holds queued work has nothing to append, and drains that work at the
        # loop's first safe checkpoint instead.
        user_record = self._ingest_input(
            session_id=session_id,
            runtime_id=resolved_runtime_id,
            user_message=user_message,
            input_role=input_role,
            input_origin=input_origin,
            input_info_id=input_info_id,
            session_config=session_config,
            turn_signature=turn_signature,
            cancellation=cancellation,
        )
        active_event_sink.on_run_status(
            session_id, resolved_runtime_id, turn_signature, "running"
        )

        conversation = self._build_conversation(session_id, resolved_runtime_id)
        if active_agent.appended_message:
            conversation.append(
                CanonicalMessage(
                    sys=InformationMetadata(
                        info_id=f"info_{uuid4().hex[:12]}",
                        parent_id=(
                            user_record.sys.info_id
                            if user_record is not None
                            else conversation[-1].sys.info_id
                            if conversation
                            else None
                        ),
                    ),
                    role="user",
                    origin="system",
                    content=active_agent.appended_message,
                )
            )
        tool_call_count = 0
        max_iterations = int(session_config.get("max_iterations", self._max_iterations))
        # This turn's tool calls, reduced to what iteration-limit evidence needs.
        tool_trace: list[ToolTraceEntry] = []
        last_agent_text = ""
        usage_snapshots: list[UsageSnapshot] = []
        # Requests whose tool only acknowledged background work. They stay open past
        # this turn, so they must survive the per-turn cancel-and-forget sweep.
        deferred_signatures: set[str] = set()
        # Whether anything applied from the inbox is worth waking the model for. A turn
        # started only to drain status updates records them and stops without inferring.
        inference_worthy = False
        accepted_update_data_type = (
            AgentRuntimeModule.PortDataType.UPDATE
            if receiver_update_data_type is None
            else receiver_update_data_type
        )

        def apply_pending_instructions() -> bool:
            """Persist queued instructions at a model-loop safe checkpoint.

            Returns whether anything was applied. Whether any of it is worth a model
            call is tracked separately in `inference_worthy`: a status update belongs
            in context but must not, on its own, cost an inference.
            """

            nonlocal inference_worthy
            if instruction_source is None:
                return False
            applied = False
            for instruction in instruction_source():
                # Every inbox item carries one member of this receiver's public
                # `PortDataType`. New input and reports share the envelope but retain
                # deliberate, distinct handlers.
                data_type, raw_payload = read_package(instruction.payload)
                accepts_data_type = (
                    isinstance(data_type, AgentRuntimeModule.PortDataType)
                    if receiver_update_data_type is None
                    else data_type is accepted_update_data_type
                )
                if data_type is not None and not accepts_data_type:
                    raise NotImplementedError(
                        "Agent runtime has no handler for port data type "
                        f"'{data_type.value}'."
                    )
                # An `update` is a report about a request this agent filed, so its data
                # is a RequestResponse. Anything else carries its text directly.
                response = (
                    RequestResponse.from_dict(raw_payload)
                    if data_type is accepted_update_data_type
                    else None
                )
                content = (
                    response.content.get("text")
                    if response is not None
                    else raw_payload.get("content")
                )
                if not isinstance(content, str) or not content.strip():
                    continue
                role = str(raw_payload.get("role") or "user")
                origin = str(raw_payload.get("origin") or "user")
                info_id = raw_payload.get("info_id")
                if isinstance(info_id, str) and info_id:
                    record, _ = self._session_service.save_message_once(
                        session_id,
                        resolved_runtime_id,
                        info_id=info_id,
                        role=role,
                        origin=origin,
                        content=content.strip(),
                        parent_id=(conversation[-1].sys.info_id if conversation else None),
                    )
                else:
                    record = self._session_service.save_message(
                        session_id=session_id,
                        runtime_id=resolved_runtime_id,
                        role=role,
                        origin=origin,
                        content=content.strip(),
                        parent_id=(conversation[-1].sys.info_id if conversation else None),
                    )
                conversation.append(self._message_record_to_model_message(record))
                # An update reaching this agent is marked with how to treat it. Ordinary
                # session input carries no mark and is always worth a turn; a reporting
                # runtime picks from the agent's vocabulary instead.
                # Absent is legitimate: ordinary session input carries no mark and
                # is always worth a turn. *Present but unrecognised* is not -- it means
                # a sender chose a policy this agent does not implement, and guessing
                # either way silently picks a behaviour on its behalf.
                raw_type = raw_payload.get("type")
                update_type = AgentUpdateType.parse(raw_type)
                if raw_type is not None and update_type is None:
                    raise NotImplementedError(
                        f"Agent runtime has no handler for update type '{raw_type}'."
                    )
                if update_type is None or update_type.warrants_inference:
                    inference_worthy = True

                # `stage` is the only thing that ends a request. A report that is not
                # the last one leaves it open, so dependents stay blocked until the
                # work actually finishes.
                if response is not None and request_controller is not None:
                    try:
                        request_controller.respond(
                            response.signature_id,
                            content.strip(),
                            final=response.closes_request,
                            success=bool(response.content.get("success", True)),
                            reporter_signature_id=response.reporter_signature_id,
                        )
                    except (KeyError, RuntimeError):
                        # No open request under that signature: a restart can lose the
                        # entry while the work keeps running (refactor.md G8). The
                        # report still reached the transcript above, which is what the
                        # agent actually needs.
                        pass
                if instruction_applied is not None:
                    instruction_applied(instruction)
                applied = True
            return applied

        try:
            if user_message is None:
                # This turn exists only because the inbox had work. Drain it first: if
                # none of it was worth a model call, record it and stop rather than
                # spending an inference to say nothing.
                apply_pending_instructions()
                if not inference_worthy:
                    active_event_sink.on_run_status(
                        session_id, resolved_runtime_id, turn_signature, "completed"
                    )
                    return AgentRunResult(
                        turn_signature=turn_signature,
                        session_id=session_id,
                        runtime_id=resolved_runtime_id,
                        response_text="",
                        tool_call_count=0,
                        status="yielded",
                        session_metadata=self._update_conversation_status(
                            session_id=session_id,
                            runtime_id=resolved_runtime_id,
                            run_status="yielded",
                            session_config=session_config,
                            usage_snapshots=usage_snapshots,
                            starts_round=user_message is not None,
                        ),
                    )

            iterations_used = 0
            iteration_budget = max_iterations
            is_subagent = active_agent.parent_runtime_id is not None
            # Set while the turn is at its limit and its self-check is unresolved.
            self_check: IterationLimitReport | None = None

            def end_at_limit(report: IterationLimitReport) -> AgentRunResult:
                return self._end_at_iteration_limit(
                    session_id=session_id,
                    runtime_id=resolved_runtime_id,
                    turn_signature=turn_signature,
                    report=report,
                    conversation=conversation,
                    tool_call_count=tool_call_count,
                    event_sink=active_event_sink,
                    session_config=session_config,
                    usage_snapshots=usage_snapshots,
                    starts_round=user_message is not None,
                    turn_start_index=turn_start_index,
                )

            while True:
                if self_check is None and iterations_used >= iteration_budget:
                    report = build_iteration_limit_report(
                        tool_trace,
                        iterations=iterations_used,
                        last_agent_text=last_agent_text,
                    )
                    # A stuck subagent is not asked: its parent takes over. A run
                    # that cannot reach the user (a quarantined child) stops too.
                    if not allow_budget_request or (is_subagent and report.looks_stuck):
                        return end_at_limit(report)
                    self_check = report
                    note = self._session_service.save_message(
                        session_id=session_id,
                        runtime_id=resolved_runtime_id,
                        role="user",
                        origin="system",
                        content=iteration_self_check_prompt(report, max_iterations),
                        parent_id=(conversation[-1].sys.info_id if conversation else None),
                    )
                    conversation.append(self._message_record_to_model_message(note))
                elif self_check is None:
                    iterations_used += 1
                self._raise_if_cancelled(cancellation)
                apply_pending_instructions()
                self._run_before_inference(
                    session_id, resolved_runtime_id, turn_signature, active_event_sink
                )
                iteration_graph, turn_boundary_info_id = self._graph_for_iteration(
                    session_id, resolved_runtime_id, turn_start_index
                )
                iteration_frame = self._frame_for_iteration(
                    session_id=session_id,
                    runtime_id=resolved_runtime_id,
                    turn_signature=turn_signature,
                )
                # The self-check offers exactly one decision; no other work runs
                # outside the budget.
                iteration_tools = (
                    [self._budget_request_definition()]
                    if self_check is not None
                    else self.list_tool_definitions(
                        active_agent.agent_area,
                        memory_enabled=bool(session_config.get("enable_memory", True)),
                    )
                )
                build_snapshot = self._snapshot_builder(
                    session_id=session_id,
                    agent=active_agent,
                    frame=iteration_frame,
                    graph=iteration_graph,
                    turn_boundary_info_id=turn_boundary_info_id,
                    messages=conversation,
                    tools=iteration_tools,
                    session_config=session_config,
                )
                compaction_key = (session_id, resolved_runtime_id)
                compaction_scope = self._compaction_scope(iteration_frame)
                context_snapshot = build_snapshot(
                    iteration_graph.compaction(compaction_scope)
                    if iteration_graph is not None
                    else None
                )
                # Under the size limit the context is sent as built; over it the
                # only remedy is compaction, never folding by size.
                context_limit = self._context_compactor.over_limit(
                    context_snapshot,
                    context_window=self._context_window(active_agent.model),
                    key=compaction_key,
                )
                if context_limit is not None:
                    context_snapshot = self._compact_context(
                        session_id=session_id,
                        runtime_id=resolved_runtime_id,
                        turn_signature=turn_signature,
                        agent=active_agent,
                        session_config=session_config,
                        graph=iteration_graph,
                        frame=iteration_frame,
                        messages=conversation,
                        turn_start_index=turn_start_index,
                        limit=context_limit,
                        build=build_snapshot,
                        usage_snapshots=usage_snapshots,
                        event_sink=active_event_sink,
                        cancellation=cancellation,
                    ).snapshot
                active_event_sink.on_agent_inference(
                    session_id, resolved_runtime_id, turn_signature, "start"
                )
                model_response = self._model_gateway.complete_context(context_snapshot)
                if model_response.usage is not None:
                    usage_snapshots.append(model_response.usage)
                    self._context_compactor.observe(
                        context_snapshot, compaction_key, model_response.usage.input_tokens
                    )
                inference_outcome = "tool_call" if model_response.tool_calls else "response"
                active_event_sink.on_agent_inference(
                    session_id,
                    resolved_runtime_id,
                    turn_signature,
                    "done",
                    outcome=inference_outcome,
                    context_tokens=(
                        model_response.usage.input_tokens
                        if model_response.usage is not None
                        else None
                    ),
                    context_window=self._context_window(active_agent.model),
                )

                # Honor a stop that arrived while the (possibly slow) model call
                # was in flight, before committing to either finalizing or tools.
                self._raise_if_cancelled(cancellation)

                # A message accepted while inference was in flight must influence
                # the next decision. Discard this stale response rather than
                # committing actions produced from context that omitted it.
                if apply_pending_instructions():
                    continue

                if not model_response.tool_calls:
                    assistant_text = model_response.content or ""
                    self._session_service.save_message(
                        session_id=session_id,
                        runtime_id=resolved_runtime_id,
                        role="agent",
                        origin="agent",
                        content=assistant_text,
                        parent_id=(
                            conversation[-1].sys.info_id if conversation else None
                        ),
                    )
                    active_event_sink.on_run_status(
                        session_id, resolved_runtime_id, turn_signature, "completed"
                    )
                    updated_metadata = self._update_conversation_status(
                        session_id=session_id,
                        runtime_id=resolved_runtime_id,
                        run_status="completed",
                        session_config=session_config,
                        usage_snapshots=usage_snapshots,
                        starts_round=user_message is not None,
                    )
                    self._notify_turn_finished(
                        session_id, resolved_runtime_id, turn_start_index
                    )
                    return AgentRunResult(
                        turn_signature=turn_signature,
                        session_id=session_id,
                        runtime_id=resolved_runtime_id,
                        response_text=assistant_text,
                        tool_call_count=tool_call_count,
                        status="completed",
                        session_metadata=updated_metadata,
                    )

                self._raise_if_cancelled(cancellation)
                active_event_sink.on_run_status(
                    session_id, resolved_runtime_id, turn_signature, "waiting"
                )
                normalized_tool_calls = [
                    RequestedToolCall(
                        id=(
                            tool_call.execution_signature
                            or new_message_id("sig_tool")
                        ),
                        name=tool_call.name,
                        arguments=self._tool_registry.resolve_arguments(
                            tool_call.name,
                            dict(tool_call.arguments),
                            workspace=active_agent.workspace,
                        ),
                    )
                    for tool_call in model_response.tool_calls
                ]
                if self_check is not None:
                    # The user decides on the agent's reason *and* the system's
                    # evidence, so the evidence rides in the confirmed arguments.
                    normalized_tool_calls = [
                        replace(
                            call,
                            arguments={
                                **dict(call.arguments),
                                "extra_iterations": max_iterations,
                                "evidence": self_check.render_text(),
                            },
                        )
                        if call.name == REQUEST_MORE_ITERATIONS_NAME
                        else call
                        for call in normalized_tool_calls
                    ]
                assistant_info_id = f"info_{uuid4().hex[:12]}"
                assistant_tool_message = CanonicalMessage(
                    sys=InformationMetadata(
                        info_id=assistant_info_id,
                        parent_id=(
                            conversation[-1].sys.info_id if conversation else None
                        ),
                    ),
                    role="agent",
                    origin="agent",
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
                if assistant_tool_message.content.strip():
                    last_agent_text = assistant_tool_message.content
                if assistant_tool_message.content:
                    active_event_sink.on_agent_message(
                        session_id,
                        resolved_runtime_id,
                        turn_signature,
                        assistant_info_id,
                        assistant_tool_message.content,
                    )
                persisted_tool_turn: list[dict[str, object]] = [
                    {
                        "role": assistant_tool_message.role,
                        "content": assistant_tool_message.content,
                        "origin": assistant_tool_message.origin,
                        "kind": assistant_tool_message.kind,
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

                # Tool calls in one provider response have no dependency metadata,
                # so they are independent signed operations. Dispatch them
                # together and wait for all; the Shell Execution Runtime applies each
                # tool's exclusive-by-default concurrency class.
                tool_call_count += len(normalized_tool_calls)
                request_graph = request_controller or RuntimeRequestController()
                signatures = tuple(tool_call.id for tool_call in normalized_tool_calls)
                request_graph.plan_independent_group(
                    tuple(
                        (tool_call.id, tool_call)
                        for tool_call in normalized_tool_calls
                    )
                )
                ready_calls = {
                    request.signature: request.payload
                    for request in request_graph.ready()
                    if request.signature in signatures
                }
                if set(ready_calls) != set(signatures):
                    raise RuntimeError("Independent tool request group was not ready.")
                try:
                    with ThreadPoolExecutor(
                        max_workers=max(1, len(normalized_tool_calls)),
                        thread_name_prefix="aiix-tool-request",
                    ) as executor:
                        futures = {
                            tool_call.id: executor.submit(
                                self._execute_tool_call,
                                session_id=session_id,
                                runtime_id=resolved_runtime_id,
                                workspace=active_agent.workspace,
                                turn_signature=turn_signature,
                                tool_call=tool_call,
                                event_sink=active_event_sink,
                                session_config=session_config,
                                cancellation=cancellation,
                                frontend_signature=frontend_signature,
                                source_runtime_id=runtime_id,
                                conduit=conduit,
                                request_graph=request_graph,
                                agent_area=active_agent.agent_area,
                                advertised_tools=frozenset(
                                    tool.name for tool in context_snapshot.tools
                                ),
                            )
                            for tool_call in ready_calls.values()
                        }
                        tool_results = []
                        for signature in signatures:
                            tool_result = futures[signature].result()
                            request_state = request_graph.get(signature)
                            if request_state.status not in TERMINAL_REQUEST_STATUSES:
                                # A tool that started background work has only
                                # acknowledged it. The acknowledgement carries the
                                # spawned runtime_id and leaves the request open; the
                                # work reports its own final response later.
                                deferred = bool(tool_result.yield_after_append)
                                if deferred:
                                    deferred_signatures.add(signature)
                                request_graph.respond(
                                    signature,
                                    tool_result,
                                    final=not deferred,
                                    success=tool_result.success,
                                )
                            tool_results.append(tool_result)
                finally:
                    for signature in signatures:
                        if signature in deferred_signatures:
                            continue
                        request = request_graph.get(signature)
                        if request.status not in TERMINAL_REQUEST_STATUSES:
                            request_graph.cancel(signature)
                    request_graph.forget(
                        tuple(
                            signature
                            for signature in signatures
                            if signature not in deferred_signatures
                        )
                    )

                rejection_reason_messages: list[CanonicalMessage] = []
                for tool_call, tool_result in zip(
                    normalized_tool_calls,
                    tool_results,
                    strict=True,
                ):
                    # The budget request is a decision about the work, not part of it.
                    if tool_call.name != REQUEST_MORE_ITERATIONS_NAME:
                        tool_trace.append(
                            ToolTraceEntry.from_call(
                                tool_call.name,
                                tool_call.arguments,
                                success=tool_result.success,
                                error=tool_result.error,
                            )
                        )
                    serialized_tool_result = json.dumps(
                        tool_result.to_agent_dict(),
                        ensure_ascii=True,
                    )
                    tool_message = CanonicalMessage(
                        sys=InformationMetadata(
                            info_id=f"info_{uuid4().hex[:12]}",
                            parent_id=tool_call.id,
                        ),
                        role="user",
                        origin="tool",
                        kind="tool_result",
                        name=tool_call.name,
                        content=serialized_tool_result,
                    )
                    conversation.append(tool_message)
                    persisted_tool_turn.append(
                        {
                            "role": tool_message.role,
                            "content": tool_message.content,
                            "origin": tool_message.origin,
                            "kind": tool_message.kind,
                            "name": tool_message.name,
                            "info_id": tool_message.sys.info_id,
                            "parent_id": tool_message.sys.parent_id,
                        }
                    )
                    rejection_reason = tool_result.conversation_user_message
                    if rejection_reason:
                        rejection_reason_messages.append(
                            CanonicalMessage(
                                sys=InformationMetadata(
                                    info_id=f"info_{uuid4().hex[:12]}",
                                    parent_id=tool_call.id,
                                ),
                                role="user",
                                origin="user_rejection",
                                kind="message",
                                content=rejection_reason,
                            )
                        )

                # Provider tool protocols require every tool result to directly
                # follow the assistant's tool calls. User rejection reasons are
                # therefore appended only after the complete result group.
                for rejection_message in rejection_reason_messages:
                    conversation.append(rejection_message)
                    persisted_tool_turn.append(
                        {
                            "role": rejection_message.role,
                            "content": rejection_message.content,
                            "origin": rejection_message.origin,
                            "kind": rejection_message.kind,
                            "info_id": rejection_message.sys.info_id,
                            "parent_id": rejection_message.sys.parent_id,
                        }
                    )

                self._session_service.save_messages(
                    session_id=session_id,
                    messages=persisted_tool_turn,
                    runtime_id=resolved_runtime_id,
                )
                # A tool may have moved the frame the loop is reasoning inside. The
                # batch is committed first, so rebuilding here mirrors the existing
                # stale-response rule: context is recomputed when reality changed
                # under the loop.
                rebuilt = self._after_tool_batch(
                    session_id=session_id,
                    runtime_id=resolved_runtime_id,
                    tool_results=tool_results,
                )
                if rebuilt is not None:
                    conversation = rebuilt
                if self_check is not None:
                    # The self-check resolved: an approved request raises the budget
                    # by the configured cap; anything else ends the turn at its limit.
                    approved = any(
                        call.name == REQUEST_MORE_ITERATIONS_NAME and result.success
                        for call, result in zip(
                            normalized_tool_calls, tool_results, strict=True
                        )
                    )
                    if not approved:
                        return end_at_limit(self_check)
                    self_check = None
                    iteration_budget += max_iterations
                yielding = any(result.yield_after_append for result in tool_results)
                if yielding:
                    # A background runtime may have reported while this tool turn was
                    # committing; its input is already queued as an instruction. Drain
                    # it, then decide on the same basis a drain-only turn uses: keep
                    # going only if something arrived that is *worth* a model call.
                    # Asking merely whether anything arrived would spend an inference
                    # on a status update explicitly marked as not warranting one, and
                    # would do so purely because of when it landed.
                    applied_at_yield = apply_pending_instructions()
                    if not (applied_at_yield and inference_worthy):
                        active_event_sink.on_run_status(
                            session_id,
                            resolved_runtime_id,
                            turn_signature,
                            "completed",
                        )
                        updated_metadata = self._update_conversation_status(
                            session_id=session_id,
                            runtime_id=resolved_runtime_id,
                            run_status="yielded",
                            session_config=session_config,
                            usage_snapshots=usage_snapshots,
                            starts_round=user_message is not None,
                        )
                        return AgentRunResult(
                            turn_signature=turn_signature,
                            session_id=session_id,
                            runtime_id=resolved_runtime_id,
                            response_text="",
                            tool_call_count=tool_call_count,
                            status="yielded",
                            session_metadata=updated_metadata,
                            after_yield=tuple(
                                result.after_append
                                for result in tool_results
                                if result.after_append is not None
                            ),
                        )
                if not yielding:
                    for result in tool_results:
                        if result.after_append is not None:
                            result.after_append()

                active_event_sink.on_run_status(
                    session_id, resolved_runtime_id, turn_signature, "running"
                )
        except RunCancelled:
            if instruction_source is not None and instruction_rejected is not None:
                for instruction in instruction_source():
                    instruction_rejected(instruction)
            active_event_sink.on_run_status(
                session_id, resolved_runtime_id, turn_signature, "interrupted"
            )
            updated_metadata = self._update_conversation_status(
                session_id=session_id,
                runtime_id=resolved_runtime_id,
                run_status="interrupted",
                session_config=session_config,
                usage_snapshots=usage_snapshots,
                starts_round=user_message is not None,
            )
            return AgentRunResult(
                turn_signature=turn_signature,
                session_id=session_id,
                runtime_id=resolved_runtime_id,
                response_text="",
                tool_call_count=tool_call_count,
                status="interrupted",
                session_metadata=updated_metadata,
            )
        except Exception:
            if instruction_source is not None and instruction_rejected is not None:
                for instruction in instruction_source():
                    instruction_rejected(instruction)
            active_event_sink.on_run_status(
                session_id, resolved_runtime_id, turn_signature, "failed"
            )
            self._update_conversation_status(
                session_id=session_id,
                runtime_id=resolved_runtime_id,
                run_status="failed",
                session_config=session_config,
                usage_snapshots=usage_snapshots,
                starts_round=user_message is not None,
            )
            raise

    def _budget_request_definition(self) -> ToolDefinition:
        """Return the registered budget-request tool, or its canonical definition."""

        return (
            self._tool_registry.get_definition(REQUEST_MORE_ITERATIONS_NAME)
            or REQUEST_MORE_ITERATIONS_DEFINITION
        )

    def _end_at_iteration_limit(
        self,
        *,
        session_id: str,
        runtime_id: str,
        turn_signature: str,
        report: IterationLimitReport,
        conversation: list[CanonicalMessage],
        tool_call_count: int,
        event_sink: RuntimeEventSink,
        session_config: dict[str, object],
        usage_snapshots: list[UsageSnapshot],
        starts_round: bool,
        turn_start_index: int,
    ) -> AgentRunResult:
        """End a turn that reached its iteration limit, without failing it.

        Reached when a stuck subagent stops, or the self-check did not get more
        budget. The reply is the evidence, written for whoever manages this agent:
        the user for a main agent (who continues by asking again), the parent for a
        subagent (which takes over).
        It is committed like any final reply, so the transcript stays well formed.
        """

        notice = (
            f"I reached this turn's iteration limit ({report.iterations} iterations) "
            "before finishing, so I stopped here.\n\n"
            f"{report.render_text()}\n\n"
            "Reply to continue from here with a fresh iteration budget, or give me "
            "a corrected direction."
        )
        self._session_service.save_message(
            session_id=session_id,
            runtime_id=runtime_id,
            role="agent",
            origin="agent",
            content=notice,
            parent_id=(conversation[-1].sys.info_id if conversation else None),
        )
        event_sink.on_run_status(session_id, runtime_id, turn_signature, "completed")
        updated_metadata = self._update_conversation_status(
            session_id=session_id,
            runtime_id=runtime_id,
            run_status="iteration_limit",
            session_config=session_config,
            usage_snapshots=usage_snapshots,
            starts_round=starts_round,
        )
        self._notify_turn_finished(session_id, runtime_id, turn_start_index)
        return AgentRunResult(
            turn_signature=turn_signature,
            session_id=session_id,
            runtime_id=runtime_id,
            response_text=notice,
            tool_call_count=tool_call_count,
            status="iteration_limit",
            session_metadata=updated_metadata,
            iteration_limit=report,
        )

    @staticmethod
    def _raise_if_cancelled(cancellation: CancellationToken | None) -> None:
        """Abort the run loop at a safe checkpoint when cancellation is requested."""

        if cancellation is not None and cancellation.is_cancelled():
            raise RunCancelled()

    def _ingest_input(
        self,
        *,
        session_id: str,
        runtime_id: str,
        user_message: str | None,
        input_role: str,
        input_origin: str,
        input_info_id: str | None,
        session_config: dict[str, object],
        turn_signature: str,
        cancellation: CancellationToken | None,
    ) -> MessageRecord | None:
        """Persist this turn's input.

        This is a seam, not merely a helper: a topic-mode engine classifies the
        input *before* it is persisted, so it can move the frame the message will
        join. The linear engine keeps today's behavior exactly.
        """

        _ = (turn_signature, cancellation)
        user_record: MessageRecord | None = None
        if user_message:
            if input_info_id:
                user_record, _ = self._session_service.save_message_once(
                    session_id,
                    runtime_id,
                    info_id=input_info_id,
                    role=input_role,
                    origin=input_origin,
                    content=user_message,
                )
            else:
                user_record = self._session_service.save_message(
                    session_id=session_id,
                    runtime_id=runtime_id,
                    role=input_role,
                    origin=input_origin,
                    content=user_message,
                )
        return user_record

    def _compaction_scope(self, frame: "TopicContextFrame | None") -> str | None:
        """Return the compaction scope of one inference's conversation.

        A linear conversation is one scope (None). A topic frame scopes compaction
        to its ACTIVE topic, whose thread is the only conversation expanded in the
        context; folded topics are never compacted.
        """

        return frame.active_topic_id if frame is not None else None

    def _compaction_stages(
        self, frame: "TopicContextFrame | None"
    ) -> tuple[CompactionStage, ...]:
        """Return the compaction pipeline for one inference.

        A linear conversation runs the conversation stages; the topic engine adds
        its graph skim after them.
        """

        _ = frame
        return CONVERSATION_STAGES

    def _snapshot_builder(
        self,
        *,
        session_id: str,
        agent: Any,
        frame: "TopicContextFrame | None",
        graph: ContextGraph | None,
        turn_boundary_info_id: str | None,
        messages: list[CanonicalMessage],
        tools: list[Any],
        session_config: dict[str, Any],
    ) -> Callable[[CompactionNode | None], ContextSnapshot]:
        """Return the inference's snapshot build as a function of its compaction node.

        Compaction rebuilds the snapshot with candidate nodes, so everything else
        about the inference is fixed here.
        """

        def build(compaction: CompactionNode | None) -> ContextSnapshot:
            return self._context_engineer.prepare_context(
                frame=frame,
                compaction=compaction,
                graph=graph,
                turn_boundary_info_id=turn_boundary_info_id,
                origin=InferenceOrigin(
                    session_id=session_id,
                    runtime_id=agent.runtime_id,
                    agent_area=agent.agent_area,
                    workspace=agent.workspace,
                    parent_runtime_id=agent.parent_runtime_id,
                ),
                target=InferenceTarget(
                    model=agent.model,
                    adapter_type=agent.adapter_type,
                    credential_name=agent.credential_name,
                ),
                messages=messages,
                tools=tools,
                session_config=session_config,
                fallback_system_prompt=self._system_prompt,
            )

        return build

    def compact_now(
        self,
        *,
        session_id: str,
        runtime_id: str,
        signature: str,
        event_sink: RuntimeEventSink | None = None,
        cancellation: CancellationToken | None = None,
    ) -> CompactionResult | None:
        """Compact the agent's context on request, between turns.

        The context is built as the next inference would see it (the transcript, or
        the ACTIVE topic's thread), then compacted with `force`: the conversation is
        summarized up to its latest safe cut whatever its size, and the topic engine
        also skims its graph. Returns None when there is nothing to compact.
        """

        if not self.started:
            raise RuntimeError("Agent runtime is not started.")
        self._raise_if_cancelled(cancellation)
        sink = event_sink or NullRuntimeEventSink()
        agent = self._session_service.get_agent(session_id, runtime_id)
        session_config = dict(agent.config)
        session_config.update(
            {
                "model": agent.model,
                "adapter_type": agent.adapter_type,
                "credential_name": agent.credential_name,
            }
        )
        turn_start_index = len(agent.messages)
        conversation = self._build_conversation(session_id, agent.runtime_id)
        graph, turn_boundary_info_id = self._graph_for_iteration(
            session_id, agent.runtime_id, turn_start_index
        )
        frame = self._frame_for_iteration(
            session_id=session_id, runtime_id=agent.runtime_id, turn_signature=signature
        )
        build = self._snapshot_builder(
            session_id=session_id,
            agent=agent,
            frame=frame,
            graph=graph,
            turn_boundary_info_id=turn_boundary_info_id,
            messages=conversation,
            tools=self.list_tool_definitions(
                agent.agent_area,
                memory_enabled=bool(session_config.get("enable_memory", True)),
            ),
            session_config=session_config,
        )
        key = (session_id, agent.runtime_id)
        scope = self._compaction_scope(frame)
        current = build(graph.compaction(scope) if graph is not None else None)
        # Without a configured limit the summary is sized against the context itself.
        limit = self._context_compactor.limit_for(
            self._context_window(agent.model)
        ) or max(self._context_compactor.estimate(current, key), 1)
        usage: list[UsageSnapshot] = []
        try:
            result = self._compact_context(
                session_id=session_id,
                runtime_id=agent.runtime_id,
                turn_signature=signature,
                agent=agent,
                session_config=session_config,
                graph=graph,
                frame=frame,
                messages=conversation,
                turn_start_index=turn_start_index,
                limit=limit,
                build=build,
                usage_snapshots=usage,
                event_sink=sink,
                cancellation=cancellation,
                force=True,
            )
        finally:
            if usage:
                self._update_conversation_status(
                    session_id, agent.runtime_id, None, session_config, usage, starts_round=False
                )
        return result if result.steps else None

    @staticmethod
    def _turn_horizon(
        messages: list[CanonicalMessage],
        transcript: list[MessageRecord],
        turn_start_index: int,
    ) -> int:
        """Return the index in `messages` where the current turn begins.

        `messages` may be a subset of the transcript (a topic's thread), so the turn
        start is found by transcript position rather than by one message id.
        """

        position = {record.sys.info_id: index for index, record in enumerate(transcript)}
        for index, message in enumerate(messages):
            if position.get(message.sys.info_id, -1) >= turn_start_index:
                return index
        return len(messages)

    def _compact_context(
        self,
        *,
        session_id: str,
        runtime_id: str,
        turn_signature: str,
        agent: Any,
        session_config: dict[str, Any],
        graph: ContextGraph | None,
        frame: "TopicContextFrame | None",
        messages: list[CanonicalMessage],
        turn_start_index: int,
        limit: int,
        build: Callable[[Any], Any],
        usage_snapshots: list[UsageSnapshot],
        event_sink: RuntimeEventSink,
        cancellation: CancellationToken | None,
        force: bool = False,
    ) -> CompactionResult:
        """Compact a context, save the result, and return it with the new snapshot.

        The scope and the pipeline come from the engine (`_compaction_scope`,
        `_compaction_stages`); the conversation compacted is only the one the
        context expands. `force` is a manual compaction; one that changed nothing
        is not saved. The summaries come from the agent's own model, and
        their usage is counted with the turn's, before the main call whose usage
        stays last. Saving can fail only on an invalid graph; the compacted
        snapshot is still used for this call, and the next over-limit call
        compacts again.
        """

        prompts = self._context_engineer.prompt_collection
        config = dict(session_config)
        config["model"] = agent.model
        config["adapter_type"] = agent.adapter_type
        config["credential_name"] = agent.credential_name

        def summarize(prompt_name: str, user_prompt: str) -> str | None:
            self._raise_if_cancelled(cancellation)
            try:
                response = self._model_gateway.complete_for_session(
                    session_config=config,
                    messages=[ModelMessage(role="user", content=user_prompt)],
                    tools=[],
                    system_prompt=prompts.load_prompt(prompt_name),
                )
            except RunCancelled:
                raise
            except Exception:  # noqa: BLE001 - a failed summary falls back to a digest
                self._raise_if_cancelled(cancellation)
                return None
            if response.usage is not None:
                usage_snapshots.append(response.usage)
            self._raise_if_cancelled(cancellation)
            return response.content

        scope = self._compaction_scope(frame)
        node_id = compaction_node_id(scope)
        transcript = self._session_service.get_agent(session_id, runtime_id).messages
        event_sink.on_run_status(session_id, runtime_id, turn_signature, "compacting")
        result = self._context_compactor.compact(
            CompactionRequest(
                key=(session_id, runtime_id),
                messages=messages,
                horizon=self._turn_horizon(messages, transcript, turn_start_index),
                current=graph.compaction(scope) if graph is not None else None,
                limit=limit,
                build=build,
                summarize=summarize,
                at=utc_now_iso(),
                node_id=node_id,
                container_id=scope if scope is not None else (
                    graph.root_id if graph is not None else "prompt"
                ),
                force=force,
            ),
            self._compaction_stages(frame),
        )
        self._raise_if_cancelled(cancellation)
        if force and not result.steps:
            return result

        def store(target: ContextGraph, _session: Any) -> None:
            self._raise_if_cancelled(cancellation)
            target.nodes[node_id] = result.node

        try:
            self._session_service.mutate_context_graph(
                session_id, store, runtime_id=runtime_id
            )
        except (ValueError, KeyError):
            pass
        if not force:
            event_sink.on_run_status(session_id, runtime_id, turn_signature, "running")
        return result

    def _graph_for_iteration(
        self,
        session_id: str,
        runtime_id: str,
        turn_start_index: int,
    ) -> tuple[ContextGraph | None, str | None]:
        """Return this agent's context graph and the current turn's first message.

        Everything before that message may fold (D7); a turn that has persisted
        nothing yet leaves every earlier exchange foldable.
        """

        agent = self._session_service.get_agent(session_id, runtime_id)
        boundary = (
            agent.messages[turn_start_index].sys.info_id
            if 0 <= turn_start_index < len(agent.messages)
            else None
        )
        return agent.context_graph, boundary

    def _frame_for_iteration(
        self,
        *,
        session_id: str,
        runtime_id: str,
        turn_signature: str,
    ) -> "TopicContextFrame | None":
        """Return the topic frame for this iteration; linear sessions have none."""

        _ = (session_id, runtime_id, turn_signature)
        return None

    def _after_tool_batch(
        self,
        *,
        session_id: str,
        runtime_id: str,
        tool_results: list[ToolResult],
    ) -> list[CanonicalMessage] | None:
        """Return a rebuilt conversation when a committed tool batch moved the frame."""

        _ = (session_id, runtime_id, tool_results)
        return None

    def _build_conversation(
        self,
        session_id: str,
        runtime_id: str,
    ) -> list[CanonicalMessage]:
        """Build model-facing conversation messages for one session agent."""

        messages = self._session_service.list_messages(session_id, runtime_id)
        return [self._message_record_to_model_message(message) for message in messages]

    def _message_record_to_model_message(self, message: MessageRecord) -> CanonicalMessage:
        """Convert one stored message into the canonical context shape."""

        return CanonicalMessage(
            sys=message.sys,
            role=message.role,
            content=message.content,
            origin=message.origin,
            kind=message.kind,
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
            "arguments": tool_call.to_dict()["arguments"],
        }

    @staticmethod
    def confirmation_signature(signature: str) -> str:
        """Return the request signature a tool call's confirmation is tracked under.

        Distinct from the tool call's own signature, which is already an open request
        for the *execution*. One signature cannot carry two requests, and these close at
        different moments: the decision first, the result after.
        """

        return f"confirm_{signature}"

    def _open_confirmation(
        self,
        request: ToolCallRequest,
        request_graph: RuntimeRequestController,
    ) -> None:
        """Register a pending decision durably and as an open request of this runtime.

        The pending entry lives with the **requester** (`D1`): the agent is the one
        blocked, so the wait belongs in its own controller rather than in a side table
        keyed by signature. What used to be a bespoke broker with its own wake-by-
        signature channel is now an ordinary open request, answered like any other.
        """

        self._session_service.set_pending_tool_interaction(
            request.session_id,
            request.signature,
            {
                "signature": request.signature,
                "runtime_id": request.runtime_id,
                "turn_signature": request.turn_signature,
                "tool_name": request.tool_name,
                "arguments": dict(request.arguments),
                "confirmation_options": list(request.confirmation_options),
                "status": "waiting_instruction",
                "requested_at": utc_now_iso(),
            },
        )
        confirm_signature = self.confirmation_signature(request.signature)
        request_graph.plan(confirm_signature, request)
        request_graph.mark_dispatched(confirm_signature)

    def _await_confirmation(
        self,
        request: ToolCallRequest,
        request_graph: RuntimeRequestController,
        event_sink: RuntimeEventSink,
        cancellation: CancellationToken | None = None,
    ) -> ToolApprovalDecision:
        """Park this worker until someone decides, or until nobody can.

        **Interrupting the run must end the wait.** Cancelling a runtime does not
        cascade into its open requests, so the token is hooked explicitly — as the
        broker did before this. Without it an interrupt leaves the worker parked on a
        decision that will never come, which is a hang rather than a failure.

        A cancelled wait is a rejection, never an exception escaping into the tool
        loop: the call simply did not get approval.
        """

        confirm_signature = self.confirmation_signature(request.signature)
        remove_cancel = (
            cancellation.add_callback(
                lambda: request_graph.cancel(confirm_signature)
            )
            if cancellation is not None
            else (lambda: None)
        )
        event_sink.on_run_status(
            request.session_id,
            request.runtime_id,
            request.turn_signature,
            "waiting_instruction",
        )
        try:
            decision = request_graph.await_response(confirm_signature)
        except RuntimeError:
            decision = ToolApprovalDecision(approved=False)
        finally:
            remove_cancel()
            request_graph.forget((confirm_signature,))
            event_sink.on_run_status(
                request.session_id,
                request.runtime_id,
                request.turn_signature,
                "running",
            )
        if not isinstance(decision, ToolApprovalDecision):
            decision = ToolApprovalDecision(approved=False)
        self._session_service.clear_pending_tool_interaction(
            request.session_id,
            request.signature,
            outcome="approved" if decision.approved else "rejected",
            message=decision.rejection_reason,
        )
        return decision

    def _execute_tool_call(
        self,
        session_id: str,
        runtime_id: str,
        workspace: str,
        turn_signature: str,
        tool_call: RequestedToolCall,
        event_sink: RuntimeEventSink,
        session_config: dict[str, object] | None = None,
        cancellation: CancellationToken | None = None,
        frontend_signature: str | None = None,
        source_runtime_id: str | None = None,
        conduit: Any = None,
        request_graph: RuntimeRequestController | None = None,
        agent_area: str = "",
        advertised_tools: frozenset[str] | None = None,
    ) -> ToolResult:
        """Request execution of one tool through the gateway and normalize failures.

        Under inversion the runtime does not run the tool itself: it emits the
        lifecycle events, then hands the call to `self._tool_gateway`, which routes
        it through `conduit` — this runtime's own, from its operation context. The
        wrapper still guarantees the runtime can continue even if execution raises.
        """

        tool_name = tool_call.name
        payload = tool_call.arguments
        tool_definition = self._tool_registry.get_definition(tool_name)
        allowed_names = {
            definition.name for definition in self.list_tool_definitions(agent_area)
        }
        if tool_definition is not None and tool_name == REQUEST_MORE_ITERATIONS_NAME:
            # Allowed only where advertised, which is the self-check inference.
            allowed_names.add(tool_name)
        # A model naming a tool this inference did not advertise is refused rather
        # than executed, even when earlier history called it.
        not_advertised = (
            advertised_tools is not None
            and tool_name in allowed_names
            and tool_name not in advertised_tools
        )
        if tool_definition is None or tool_name not in allowed_names or not_advertised:
            request = ToolCallRequest(
                turn_signature=turn_signature,
                session_id=session_id,
                runtime_id=runtime_id,
                signature=tool_call.id,
                tool_name=tool_name,
                arguments=payload,
                stream_id=f"stream_{tool_call.id}",
            )
            failure = ToolResult(
                tool_name=tool_name,
                success=False,
                error=(
                    f"Tool '{tool_name}' was not offered in this request."
                    if not_advertised
                    else f"Tool '{tool_name}' is unavailable in agent area "
                    f"'{agent_area}'."
                ),
            )
            event_sink.on_tool_call_requested(request)
            event_sink.on_tool_failed(request, failure)
            return failure
        policy_decision = self._tool_call_policy.evaluate(
            tool_name=tool_name,
            arguments=payload,
            tool_definition=tool_definition,
            session_id=session_id,
        )
        if (
            tool_definition is not None
            and tool_definition.requires_confirmation
            and not policy_decision.requires_confirmation
        ):
            # A definition that always asks (such as `request_more_iterations`) asks
            # whatever the policy decided for its arguments.
            policy_decision = ToolCallPolicyDecision(
                requires_confirmation=True,
                confirmation_options=["approve", "reject"],
                reason=policy_decision.reason,
            )
        confirmation_options = list(policy_decision.confirmation_options)
        if policy_decision.requires_confirmation and not confirmation_options:
            confirmation_options = ["approve", "reject"]
        request = ToolCallRequest(
            turn_signature=turn_signature,
            session_id=session_id,
            runtime_id=runtime_id,
            signature=tool_call.id,
            tool_name=tool_name,
            arguments=payload,
            requires_confirmation=policy_decision.requires_confirmation,
            confirmation_options=confirmation_options,
            stream_id=f"stream_{tool_call.id}",
        )
        # A confirmation is an open request of *this* runtime, so it needs this
        # runtime's controller. Without one there is nowhere to park the wait and
        # nothing that could answer it, which is a refusal rather than a hang.
        awaiting_confirmation = (
            policy_decision.requires_confirmation and request_graph is not None
        )
        if policy_decision.requires_confirmation and request_graph is None:
            event_sink.on_tool_call_requested(request)
            rejected_result = ToolResult(
                tool_name=tool_name,
                success=False,
                error="No confirmation handler is available.",
            )
            event_sink.on_tool_failed(request, rejected_result)
            return rejected_result
        if awaiting_confirmation:
            # Durably registered *before* the ask goes out, so a decision can never
            # arrive for something no record shows as pending.
            self._open_confirmation(request, request_graph)

        event_sink.on_tool_call_requested(request)

        if awaiting_confirmation:
            decision = self._await_confirmation(
                request,
                request_graph,
                event_sink,
                cancellation,
            )
            if not decision.approved:
                rejected_result = ToolResult(
                    tool_name=tool_name,
                    success=False,
                    error="User rejected the tool call request.",
                    conversation_user_message=decision.rejection_reason,
                )
                event_sink.on_tool_failed(request, rejected_result)
                return rejected_result

        event_sink.on_tool_started(request)
        exec_request = ToolExecRequest(
            tool_name=tool_name,
            signature=tool_call.id,
            arguments=payload,
            session_id=session_id,
            turn_signature=turn_signature,
            workspace=workspace,
            stream_id=request.stream_id,
            frontend_signature=frontend_signature,
            source_runtime_id=source_runtime_id,
            runtime_kind=tool_definition.runtime_kind,
        )
        try:
            tool_result = self._tool_gateway.execute(
                exec_request,
                conduit=conduit,
                event_sink=event_sink,
                session_config=session_config,
                cancellation=cancellation,
            )
            if tool_result.success:
                if not (
                    tool_name == "shell_command"
                    and str(payload.get("mode", "foreground")) == "job"
                ):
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
        runtime_id: str,
        run_status: str | None,
        session_config: dict[str, object],
        usage_snapshots: list[UsageSnapshot],
        starts_round: bool,
    ):
        """Persist the latest conversation cost/status summary on the session.

        This keeps agent metadata ready for UI inspection without making durable
        session records a second operational lifecycle authority.

        A round spans from one user input to the next and may hold several turns.
        A turn that starts from user input opens a new round; a drain-only turn (a
        yielded child or detached job reporting back) continues the current round,
        so its usage adds to it. Between turns (run_status=None), only session
        totals advance, including for summarizer calls billed before cancellation.
        """

        agent = self._session_service.get_agent(session_id, runtime_id)
        existing_status = agent.metadata.get("conversation_status", {})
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
        previous_estimated_cost = self._coerce_float(
            existing_status.get("total_estimated_cost_usd")
        )
        # The realized context is what the provider counted for the last call: the
        # context snapshot after adapter translation, tool definitions included. A
        # run with no model call leaves the last measurement standing.
        if usage_snapshots:
            context_tokens: int | None = usage_snapshots[-1].input_tokens
            context_window = self._context_window(usage_snapshots[-1].model)
        else:
            stored_context = existing_status.get("context_tokens")
            context_tokens = (
                self._coerce_int(stored_context) if stored_context is not None else None
            )
            context_window = self._coerce_int(existing_status.get("context_window_tokens")) or None
        if starts_round:
            previous_round_tokens = 0
            previous_round_cost = 0.0
        else:
            previous_round_tokens = self._coerce_int(existing_status.get("last_round_tokens"))
            previous_round_cost = self._coerce_float(
                existing_status.get("last_round_estimated_cost_usd")
            )

        model = self._resolve_status_model_name(session_config, usage_snapshots)
        provider = (
            usage_snapshots[-1].provider
            if usage_snapshots
            else ("anthropic" if model.startswith("claude-") else "openai")
        )

        status = {
            **existing_status,
            "total_model_calls": previous_total_calls + run_model_call_count,
            "total_input_tokens": previous_input_tokens + run_input_tokens,
            "total_cached_input_tokens": previous_cached_input_tokens + run_cached_input_tokens,
            "total_output_tokens": previous_output_tokens + run_output_tokens,
            "total_tokens": previous_total_tokens + run_total_tokens,
            "total_estimated_cost_usd": round(
                previous_estimated_cost + run_estimated_cost_usd,
                8,
            ),
            "updated_at": utc_now_iso(),
        }
        if run_status is not None:
            status.update(
                provider=provider,
                model=model,
                last_round_tokens=previous_round_tokens + run_total_tokens,
                last_round_estimated_cost_usd=round(previous_round_cost + run_estimated_cost_usd, 8),
                context_tokens=context_tokens,
                context_window_tokens=context_window,
                last_turn_status=run_status,
            )
        updated_agent = self._session_service.update_agent_metadata(
            session_id=session_id,
            runtime_id=runtime_id,
            metadata={"conversation_status": status},
            merge=True,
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

    def _context_window(self, model: str) -> int | None:
        """Return one model's context limit from the catalog, when known."""

        if self._model_catalog is None or not model:
            return None
        return self._model_catalog.context_window(model)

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
