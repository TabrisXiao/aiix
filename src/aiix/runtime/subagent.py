"""Subagent wrapper for delegated, context-isolated specialist work.

Rather than re-implementing the model/tool loop, a subagent reuses the normal
`AgentRuntime`. This wrapper only does the subagent-specific work around that
runtime:

- resolve the requested subagent working area
- turn the area into an independently configured nested agent
- drive a dedicated (`shell_command` + `apply_patch`) `AgentRuntime` on that agent
- parse the final assistant reply into a structured `SubagentResult`

Because the runtime is reused, every major-agent capability (context assembly,
the tool loop, lifecycle events, the tool policy, the injected environment brief)
applies to subagents automatically. Subagent behavior is customized purely by the
area/config handed to the runtime, not by a separate execution path.

Isolation of the major context still holds: each agent owns a separate transcript
inside the shared session. Only the compact delegation record and parsed feedback
cross back through the delegate tool.
"""

from __future__ import annotations

import json
import re
import threading
from dataclasses import dataclass, field
from typing import Callable, Protocol

from aiix.orchestration.session_service import SessionService
from aiix.config.agent_areas import SUBAGENT_AUDIENCE, AgentArea, AgentAreaRegistry
from aiix.runtime.agent import (
    AgentRuntime,
    NullRuntimeEventSink,
    RuntimeEventSink,
    SubagentEventInfo,
)
from aiix.domain.protocol import new_message_id
from aiix.runtime.runtime_modules import SubagentRuntimeModule
from aiix.runtime.runtime_object import RuntimeOperationContext, RuntimeOperationKey
from aiix.runtime.runtime_registry import RuntimeRegistry
from aiix.runtime.runtime_completion import BackgroundResult, BackgroundResultSink
from aiix.runtime.runtime_scheduler import RuntimeAdmissionError, RuntimeResourceClaim

_DEFAULT_CONFIDENCE = 0.5
_INHERITED_CONFIG_KEYS = ("model", "credential_name")



class SubagentAreaHooks(Protocol):
    """What a module-area agent needs from the module that contributed its area."""

    def area_workspace(
        self,
        area_name: str,
        *,
        session_id: str,
        runtime_id: str,
        parent_runtime_id: str,
        session_workspace: str,
    ) -> str | None:
        """Return the agent's own workspace, or None for the session's."""

    def area_agent_ended(
        self,
        area_name: str,
        end_state: str,
        *,
        session_id: str,
        runtime_id: str,
        parent_runtime_id: str,
        session_workspace: str,
        handoff_job_signatures: tuple[str, ...] = (),
    ) -> None:
        """Report that the agent's runtime ended in `end_state`."""

@dataclass(slots=True)
class SubagentResult:
    """Capture the terminal result produced inside a subagent runtime."""

    subagent_area: str
    success: bool
    result: str
    runtime_id: str | None = None
    critical_steps: list[str] = field(default_factory=list)
    references: list[str] = field(default_factory=list)
    confidence: float = 0.0
    tool_calls: int = 0
    error: str | None = None
    status: str = "completed"
    handoff_job_signatures: tuple[str, ...] = ()
    # For `status == "iteration_limit"`: whether it stopped because it looked stuck.
    looks_stuck: bool = False


@dataclass(slots=True)
class SubagentStart:
    """Return the immediate outcome of starting one asynchronous subagent."""

    subagent_area: str
    success: bool
    runtime_id: str | None = None
    status: str = "failed"
    error: str | None = None
    # No `release` callable: the parent releases the subagent by sending it a
    # `SubagentRuntimeModule.PortDataType.PROCEED` package, addressed by `runtime_id`.
    # A callable handed across runtimes is exactly what a port replaces.


class SubagentService:
    """Run delegated subagents by reusing a dedicated `AgentRuntime`.

    The service owns area resolution, nested-agent creation, the
    `signal.subagent.*` brackets, result parsing, and error handling. The actual
    inference loop belongs to the injected `subagent_runtime`.
    """

    def __init__(
        self,
        runtime_factory: Callable[[], AgentRuntime],
        session_service: SessionService,
        area_registry: AgentAreaRegistry,
        runtime_registry: RuntimeRegistry,
        area_hooks: "SubagentAreaHooks | None" = None,
    ) -> None:
        """Store the runtime and services used to run subagents.

        `area_hooks` (the module manager) gives an agent of a module area its own
        workspace and is told when its runtime ends.
        """

        self._area_hooks = area_hooks
        self._memory_event = getattr(area_hooks, "memory_event", None)
        self._runtime_factory = runtime_factory
        self._session_service = session_service
        self._area_registry = area_registry
        self._runtime_registry = runtime_registry
        self._result_sink: BackgroundResultSink | None = None
        self._event_sink_factory: Callable[[str | None], RuntimeEventSink] | None = None
        # One gate per waiting subagent, released when its `PROCEED` package arrives.
        self._start_gates: dict[str, threading.Event] = {}
        self._gates_lock = threading.Lock()

    def set_result_sink(self, sink: BackgroundResultSink) -> None:
        """Bind the orchestrator-owned conduit for reporting final results."""

        self._result_sink = sink

    def set_event_sink_factory(
        self,
        factory: Callable[[str | None], RuntimeEventSink],
    ) -> None:
        """Bind how a subagent builds the sink it reports its own events through.

        A subagent used to be handed the *parent's* live sink. That made the parent's
        in-process object part of the subagent's interface, which is precisely what
        cannot travel in a package. It now builds its own from the Orchestrator,
        correlated to the same originating request, so the two are equivalent to a
        reader while the coupling is gone.
        """

        self._event_sink_factory = factory

    def available_areas(self) -> list[AgentArea]:
        """Return configured subagent areas for tool-schema generation."""

        return self._area_registry.list_areas(SUBAGENT_AUDIENCE)

    def create_subagent_runtime(
        self,
        session_id: str | None,
        source_runtime_id: str,
    ) -> "RuntimeObject | None":
        """Mint one fresh subagent runtime, ready to be sent its task as a package.

        This is what `create_runtime("subagent")` resolves to. The runtime is created
        before its task is known, which is possible because the engine is
        task-independent: the area, config and prompt all arrive in the package.
        """

        runtime_id = new_message_id("runtime_subagent")
        engine = self._runtime_factory()
        try:
            runtime = self._runtime_registry.create(
                runtime_kind="subagent",
                session_id=session_id,
                runtime_id=runtime_id,
                parent_runtime_id=source_runtime_id,
                signature=new_message_id("sig_subagent"),
                module=SubagentRuntimeModule(engine, self._run_task),
                persistent=False,
                admission_timeout=None,
            )
        except RuntimeAdmissionError:
            engine.stop()
            return None
        runtime.set_inbox_pending_handler(self._drain_subagent_inbox)
        return runtime

    def _drain_subagent_inbox(self, runtime_id: str) -> None:
        """Apply what arrives for one subagent: its task, then its release.

        Two data types, and the order between them matters rather than the order they
        arrive in. `TASK` starts the operation; `PROCEED` opens the gate the operation
        is waiting behind. A release that arrives first simply sets a gate nobody is
        waiting on yet, which is why the gate is created at task time and the release
        is idempotent.
        """

        from aiix.orchestration.ports import read_package

        runtime = self._runtime_registry.get(runtime_id)
        if runtime is None:
            return
        for instruction in runtime.drain_instructions():
            data_type, data = read_package(instruction.payload)
            if data_type is SubagentRuntimeModule.PortDataType.PROCEED:
                self._release_gate(runtime_id)
                continue
            if data_type is SubagentRuntimeModule.PortDataType.UPDATE:
                # The running AgentRuntime consumes reports at its own safe
                # checkpoints. The inbox callback only classifies the package; it
                # must not steal an update from the active operation.
                runtime.queue_instruction(instruction, notify=False)
                continue
            if data_type is not SubagentRuntimeModule.PortDataType.TASK:
                raise NotImplementedError(
                    "Subagent runtime has no handler for port data type "
                    f"'{getattr(data_type, 'value', '(untyped)')}'."
                )
            self._begin_task(runtime, dict(data))

    def _release_gate(self, runtime_id: str) -> None:
        """Let one waiting subagent run, or record that it may when it starts."""

        with self._gates_lock:
            gate = self._start_gates.setdefault(runtime_id, threading.Event())
        gate.set()

    def _begin_task(self, runtime, spec: dict[str, object]) -> None:
        """Set up and start the one operation this subagent runtime exists to run.

        Everything that can fail here — an unknown area, agent creation, admission —
        fails *after* the runtime exists, so it is reported the way any other
        background failure is: as a completion carrying the error. A `send` returns
        admission, never an outcome, so there is no caller left holding a return value
        to put it in.
        """

        runtime_id = runtime.runtime_id
        parent_session_id = str(spec.get("parent_session_id") or "")
        parent_tool_signature = str(spec.get("parent_tool_signature") or "")
        task_name = str(spec.get("task_name") or "")
        subagent_area = str(spec.get("subagent_area") or "")
        frontend_signature = spec.get("frontend_signature")
        frontend_signature = (
            str(frontend_signature)
            if isinstance(frontend_signature, str)
            else None
        )

        sink: RuntimeEventSink = (
            self._event_sink_factory(frontend_signature)
            if self._event_sink_factory is not None
            else NullRuntimeEventSink()
        )

        def event_info(**overrides: object) -> SubagentEventInfo:
            base = {
                "parent_session_id": parent_session_id,
                "parent_signature": str(spec.get("parent_signature") or ""),
                "parent_tool_signature": parent_tool_signature,
                "subagent_runtime_id": runtime_id,
                "subagent_area": subagent_area,
                "task_name": task_name,
            }
            base.update(overrides)
            return SubagentEventInfo(**base)  # type: ignore[arg-type]

        def report_failure(message: str) -> None:
            """Report a start failure the same way a run failure is reported."""

            try:
                sink.on_subagent_failed(event_info(error=message))
            except Exception:  # noqa: BLE001
                pass
            self._submit_completion(
                parent_session_id,
                runtime_id,
                subagent_area,
                task_name,
                SubagentResult(
                    subagent_area=subagent_area,
                    success=False,
                    result="",
                    runtime_id=runtime_id,
                    error=message,
                    status="failed",
                ),
                parent_tool_signature,
            )
            self._runtime_registry.cancel_runtime(runtime_id, message)

        # `parent_runtime_id` means "the runtime this work reports to", not whoever
        # created it. Creation goes through the *tool* runtime's conduit, but the
        # requester waiting on this delegation is the agent. Same rule as shell jobs:
        # startup reconciliation writes a lost-work notice into the parent's
        # transcript, and parented to the tool runtime it lands where nothing reads it.
        reports_to = str(
            spec.get("parent_runtime_id") or spec.get("source_runtime_id") or ""
        )
        # A subagent *is* an agent, so a session scopes it (`D7`) -- but the tool
        # runtime that created it has no session to inherit, so it comes from the spec.
        self._runtime_registry.reparent(
            runtime.runtime_id,
            reports_to,
            session_id=parent_session_id,
        )

        try:
            area = self._area_registry.get_area(subagent_area, SUBAGENT_AUDIENCE)
        except Exception as exc:  # noqa: BLE001
            report_failure(str(exc))
            return

        session_config = spec.get("session_config")
        origin_command_call_id = spec.get("origin_command_call_id")
        source_runtime_id = str(spec.get("source_runtime_id") or "")
        session_workspace = ""
        agent_workspace: str | None = None
        if area.module_id is not None and self._area_hooks is not None:
            try:
                session_workspace = self._session_service.get_session(
                    parent_session_id
                ).workspace
                agent_workspace = self._area_hooks.area_workspace(
                    area.name,
                    session_id=parent_session_id,
                    runtime_id=runtime_id,
                    parent_runtime_id=source_runtime_id,
                    session_workspace=session_workspace,
                )
            except BaseException as exc:  # noqa: BLE001
                report_failure(f"Subagent workspace setup failed: {exc}")
                return

        def ended(end_state: str, handoffs: tuple[str, ...] = ()) -> None:
            """Tell the area's module this agent's runtime ended."""

            if self._memory_event:
                self._memory_event("child_end", runtime_id)
            if area.module_id is None or self._area_hooks is None:
                return
            self._area_hooks.area_agent_ended(
                area.name,
                end_state,
                session_id=parent_session_id,
                runtime_id=runtime_id,
                parent_runtime_id=source_runtime_id,
                session_workspace=session_workspace,
                handoff_job_signatures=handoffs,
            )

        try:
            agent = self._session_service.create_agent(
                parent_session_id,
                agent_area=area.name,
                agent_config=self._build_subagent_config(
                    area,
                    session_config if isinstance(session_config, dict) else None,
                ),
                parent_runtime_id=source_runtime_id,
                task_name=task_name,
                runtime_id=runtime_id,
                workspace=agent_workspace,
                metadata=(
                    {
                        "created_by": {
                            "kind": "command_tool_call",
                            "command_call_id": origin_command_call_id,
                        }
                    }
                    if origin_command_call_id
                    else {}
                ),
            )
        except BaseException as exc:  # noqa: BLE001
            report_failure(f"Subagent agent creation failed: {exc}")
            ended("failed")
            return

        # The gate the operation waits behind. Created here rather than at `create`
        # time so a `proceed` that raced ahead has somewhere to land.
        with self._gates_lock:
            self._start_gates.setdefault(runtime_id, threading.Event())

        task_spec = dict(spec)
        task_spec["area"] = area
        task_spec["runtime_id"] = runtime_id
        task_spec["sink"] = sink

        def complete(result: SubagentResult) -> None:
            """Submit the terminal result as a fresh main-agent request."""

            try:
                if result.status == "iteration_limit":
                    sink.on_subagent_iteration_limit(
                        event_info(
                            tool_calls=result.tool_calls,
                            summary=result.result,
                            looks_stuck=result.looks_stuck,
                        )
                    )
                elif result.status == "yielded":
                    sink.on_subagent_yielded(
                        event_info(
                            tool_calls=result.tool_calls,
                            summary=result.result,
                            handoff_job_signatures=result.handoff_job_signatures,
                        )
                    )
                else:
                    sink.on_subagent_completed(
                        event_info(
                            tool_calls=result.tool_calls,
                            reference_count=len(result.references),
                            confidence=result.confidence,
                        )
                    )
            except Exception:  # noqa: BLE001
                pass
            self._submit_completion(
                parent_session_id,
                runtime_id,
                area.name,
                task_name,
                result,
                parent_tool_signature,
            )
            ended(
                result.status if result.success else "failed",
                tuple(result.handoff_job_signatures or ()),
            )

        def fail(exc: BaseException) -> None:
            """Dispatch a transient failure without storing it in RuntimeRecord."""

            result = SubagentResult(
                subagent_area=area.name,
                success=False,
                result="",
                runtime_id=runtime_id,
                error=str(exc),
                status="failed",
            )
            try:
                sink.on_subagent_failed(event_info(error=str(exc)))
            except Exception:  # noqa: BLE001
                pass
            self._submit_completion(
                parent_session_id,
                runtime_id,
                area.name,
                task_name,
                result,
                parent_tool_signature,
            )
            ended("failed")

        try:
            started = runtime.start_operation(
                RuntimeOperationKey(
                    source_runtime_id=str(
                        spec.get("parent_runtime_id")
                        or spec.get("source_runtime_id")
                        or "runtime_parent_unknown"
                    ),
                    signature=str(spec.get("signature") or runtime.record.signature or ""),
                ),
                task_spec,
                on_result=complete,
                on_error=fail,
                before_start=lambda: sink.on_subagent_started(
                    event_info(task=str(spec.get("task") or ""))
                ),
                thread_name=f"aiix-subagent-{runtime_id}",
                resource_claims=(
                    RuntimeResourceClaim("provider", agent.adapter_type),
                ),
                admission_timeout=None,
            )
        except Exception as exc:  # noqa: BLE001
            runtime.request_cancel("subagent start failed")
            report_failure(str(exc))
            ended("failed")
            return
        if not started:
            report_failure(
                getattr(started, "message", None) or "Subagent start failed."
            )
            ended("failed")
            return

        def remove_when_terminal() -> None:
            runtime.wait()
            self._runtime_registry.remove_terminal(runtime_id)

        threading.Thread(
            target=remove_when_terminal,
            name=f"aiix-subagent-cleanup-{runtime_id}",
            daemon=True,
        ).start()

    def _run_task(
        self,
        engine: AgentRuntime,
        runtime_context: RuntimeOperationContext,
        spec: object,
    ) -> SubagentResult:
        """Run and parse the isolated agent inside its one-shot wrapper."""

        assert isinstance(spec, dict)
        area = spec["area"]
        runtime_id = str(spec["runtime_id"])
        sink = spec["sink"]
        parent_session_id = str(spec.get("parent_session_id") or "")
        frontend_signature = spec.get("frontend_signature")

        with self._gates_lock:
            gate = self._start_gates.setdefault(runtime_id, threading.Event())
        # Wait for the parent to say it has committed. The signal crosses runtimes as
        # a `PROCEED` package; this Event is only how the arrival reaches this thread,
        # which is a detail inside one runtime rather than an interface.
        gate.wait()
        with self._gates_lock:
            self._start_gates.pop(runtime_id, None)

        if runtime_context.is_cancelled():
            raise RuntimeError(
                "Subagent was cancelled before its parent context committed."
            )
        # Internet content stays inside the quarantined child transcript. The parent
        # and frontend receive only the child's parsed terminal synthesis/brackets.
        engine_sink = (
            NullRuntimeEventSink()
            if area.name == "internet_researcher"
            else sink
        )

        memory_enabled = (
            self._memory_event and self._area_hooks.memory and "internet" not in area.tool_groups
            and self._session_service.get_agent_config(parent_session_id).get("enable_memory", True)
        )
        context_allowed = area.module_id is None or area.allow_memory_context
        reports_allowed = area.module_id is None or area.allow_memory_reports
        if memory_enabled and (context_allowed or reports_allowed):
            task = self._compose_task(str(spec.get("task") or ""), spec.get("context_hints"))
            self._memory_event("child_start", parent_session_id, runtime_id, area.name,
                               task, runtime_context.is_cancelled, context_allowed, reports_allowed)
        run_result = engine.run_message(
            session_id=parent_session_id,
            user_message=self._compose_task(
                str(spec.get("task") or ""),
                spec.get("context_hints") if isinstance(spec.get("context_hints"), str) else None,
            ),
            event_sink=engine_sink,
            cancellation=runtime_context.cancellation,
            frontend_signature=(
                str(frontend_signature)
                if isinstance(frontend_signature, str)
                else None
            ),
            runtime_id=runtime_context.runtime_id,
            turn_signature=runtime_context.key.signature,
            request_controller=runtime_context.requests,
            conduit=runtime_context.conduit,
            instruction_source=runtime_context.drain_instructions,
            receiver_update_data_type=SubagentRuntimeModule.PortDataType.UPDATE,
            # A quarantined child's prompts cannot reach the user, so it never
            # asks for more budget; at its limit it stops and its parent takes over.
            allow_budget_request=area.name != "internet_researcher",
        )
        if run_result.status == "iteration_limit":
            # Stopped at its limit: it looked stuck, or more budget was not granted.
            # Not a failure: the evidence goes back and the parent takes over.
            report = run_result.iteration_limit
            if report is not None and report.looks_stuck:
                why = "It looked stuck, so it stopped without asking for more budget."
            else:
                why = "More iterations were not granted."
            return SubagentResult(
                subagent_area=area.name,
                success=True,
                result=(
                    f"Stopped at its iteration limit. {why} Take the work over: "
                    "diagnose the problem and either start a new subagent with a "
                    "corrected, more specific task or handle it yourself.\n"
                    + (report.render_text() if report is not None else "")
                )[: int(area.summary_budget or 2000)],
                runtime_id=runtime_id,
                tool_calls=run_result.tool_call_count,
                status="iteration_limit",
                looks_stuck=bool(report is not None and report.looks_stuck),
            )
        if run_result.status == "yielded":
            for callback in run_result.after_yield:
                callback()
            summary, handoff_job_signatures = self._yield_details(
                parent_session_id,
                runtime_id,
            )
            return SubagentResult(
                subagent_area=area.name,
                success=True,
                result=summary[: int(area.summary_budget or 2000)],
                runtime_id=runtime_id,
                tool_calls=run_result.tool_call_count,
                status="yielded",
                handoff_job_signatures=handoff_job_signatures,
            )
        if run_result.status != "completed":
            raise RuntimeError(f"Subagent run ended with status: {run_result.status}")
        answer = run_result.response_text
        if memory_enabled and reports_allowed:
            import re
            section = self._area_hooks.memory_hooks.section
            if section:
                parts = re.split(r"(?im)^\s*" + re.escape(section) + r":\s*", answer, maxsplit=1)
                if len(parts) == 2:
                    answer, report = parts
                    session = self._session_service.get_session(parent_session_id)
                    evidence = self._observations(session.agents[runtime_id].messages)
                    self._memory_event("child_report", parent_session_id, runtime_id, report, evidence)
        critical_steps, result, references, confidence = self._parse_final_answer(answer)
        return SubagentResult(
            subagent_area=area.name,
            success=True,
            result=result[: int(area.summary_budget or 2000)],
            runtime_id=runtime_id,
            critical_steps=critical_steps,
            references=references,
            confidence=confidence,
            tool_calls=run_result.tool_call_count,
        )

    def _yield_details(
        self,
        session_id: str,
        runtime_id: str,
    ) -> tuple[str, tuple[str, ...]]:
        """Read the committed yield tool result from the subagent transcript."""

        for message in reversed(
            self._session_service.list_messages(session_id, runtime_id=runtime_id)
        ):
            if message.kind != "tool_result" or message.name != "yield_control":
                continue
            try:
                payload = json.loads(message.content)
            except (TypeError, json.JSONDecodeError):
                break
            output = payload.get("output") if isinstance(payload, dict) else None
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

    def start(
        self,
        conduit: Any,
        subagent_area: str,
        task_name: str,
        task: str,
        context_hints: str | None,
        session_config: dict[str, object] | None,
        parent_session_id: str,
        source_runtime_id: str,
        parent_signature: str,
        parent_tool_signature: str,
        frontend_signature: str | None = None,
        origin_command_call_id: str | None = None,
        parent_runtime_id: str | None = None,
    ) -> SubagentStart:
        """Create one subagent runtime and send it its task.

        Two steps, as for shell jobs: the Orchestrator creates, and the work travels
        as a package. Only the *request* is validated here — an unknown subagent area
        is a bad ask and is worth answering immediately. Everything after creation is
        the subagent's own to report, because `send` returns admission and never an
        outcome.
        """

        from aiix.orchestration.ports import PORT_ACCEPTED, build_package

        if conduit is None:
            return SubagentStart(
                subagent_area=subagent_area,
                success=False,
                error="Delegation requires a port conduit.",
            )
        try:
            area = self._area_registry.get_area(subagent_area, SUBAGENT_AUDIENCE)
        except Exception as exc:  # noqa: BLE001
            return SubagentStart(
                subagent_area=subagent_area,
                success=False,
                error=str(exc),
            )

        runtime_id = conduit.create_runtime("subagent")
        if not runtime_id:
            return SubagentStart(
                subagent_area=area.name,
                success=False,
                error="No subagent runtime could be created.",
            )
        outcome = conduit.get_port(runtime_id).send(
            build_package(
                SubagentRuntimeModule.PortDataType.TASK,
                subagent_area=area.name,
                task_name=task_name,
                task=task,
                context_hints=context_hints,
                session_config=session_config,
                parent_session_id=parent_session_id,
                source_runtime_id=source_runtime_id,
                parent_signature=parent_signature,
                parent_tool_signature=parent_tool_signature,
                frontend_signature=frontend_signature,
                origin_command_call_id=origin_command_call_id,
                parent_runtime_id=parent_runtime_id,
                signature=parent_tool_signature,
            )
        )
        if outcome != PORT_ACCEPTED:
            self._runtime_registry.cancel_runtime(runtime_id, f"subagent {outcome}")
            return SubagentStart(
                subagent_area=area.name,
                success=False,
                runtime_id=runtime_id,
                error=f"Subagent task was not accepted: {outcome}",
            )
        return SubagentStart(
            subagent_area=area.name,
            success=True,
            runtime_id=runtime_id,
            status="running",
        )


    def _submit_completion(
        self,
        session_id: str,
        runtime_id: str,
        subagent_area: str,
        task_name: str,
        result: SubagentResult,
        parent_tool_signature: str,
    ) -> None:
        """Report the final result of this subagent to the request that started it.

        `parent_tool_signature` is the parent's `start_subagent` tool-call signature.
        It is what closes the still-open request rather than appending an
        uncorrelated message, so the parent stops waiting on work that finished.

        The report is output in the subagent's own transcript but *input* in the
        parent's, so it projects to the parent's user role. Keeping it role=agent
        would place an assistant message last before the parent's next inference,
        which providers read as a prefill to continue rather than a turn to answer.
        `origin="subagent"` carries the provenance instead.
        """

        if self._result_sink is None or not parent_tool_signature:
            return
        payload: dict[str, object] = {
            "runtime_id": runtime_id,
            "subagent_area": subagent_area,
            "task_name": task_name,
            "result": result.status if result.success else "failed",
            "content": result.result if result.success else (result.error or "Subagent failed."),
        }
        if result.critical_steps:
            payload["critical_steps"] = list(result.critical_steps)
        if result.references:
            payload["references"] = list(result.references)
        self._result_sink(
            BackgroundResult(
                session_id=session_id,
                signature=parent_tool_signature,
                reporter_signature=runtime_id,
                origin="subagent",
                content="Subagent completion:\n" + json.dumps(
                    payload,
                    ensure_ascii=False,
                    sort_keys=True,
                ),
                info_id=(
                    "info_subagent_completion_"
                    + runtime_id.removeprefix("runtime_subagent_")
                ),
                success=result.success,
                target_runtime_id=(
                    self._runtime_registry.get(runtime_id).record.parent_runtime_id
                    if self._runtime_registry.get(runtime_id) is not None
                    else None
                ),
            )
        )

    def _build_subagent_config(
        self,
        area: AgentArea,
        parent_config: dict[str, object] | None,
    ) -> dict[str, object]:
        """Turn a subagent area into an isolated agent config override.

        Provider/model/credential settings are inherited from the parent agent so
        the subagent uses the same model access. Everything else comes from the
        area. The parent controls frozen context separately from memory tools.
        """

        config: dict[str, object] = {}
        if parent_config:
            config.update(
                {key: parent_config[key] for key in _INHERITED_CONFIG_KEYS if key in parent_config}
            )
        config.update(
            {
                "agent_area": area.name,
                "instruction_prompt": "",
                "enable_memory": False,
                "max_iterations": int(area.max_iterations or 12),
            }
        )
        return config

    def _compose_task(self, task: str, context_hints: str | None) -> str:
        """Combine the task with optional context hints into the seed message."""

        seed = task.strip()
        if context_hints and context_hints.strip():
            seed = f"{seed}\n\nContext hints:\n{context_hints.strip()}"
        return seed

    @staticmethod
    def _observations(messages):
        """Bound direct shell output, excluding arguments and echoed input."""
        lines = []
        for record in messages[-20:]:
            if (record.kind != "tool_result" or record.origin != "tool"
                    or record.name != "shell_command"):
                continue
            try:
                result = json.loads(record.content)
            except (TypeError, ValueError):
                continue
            output = result.get("output") if isinstance(result, dict) else None
            if not isinstance(output, dict):
                continue
            command = str(output.get("command", "")).casefold()
            if not command or re.search(r"\b(echo|printf|write-output|write-host|print)\b", command):
                continue
            for channel in ("stdout", "stderr"):
                for line in str(output.get(channel) or "")[:1500].splitlines():
                    line = line.strip()
                    if line and line.casefold() not in command:
                        lines.append(line)
        return tuple(lines[-24:])

    def _parse_final_answer(
        self,
        content: str,
    ) -> tuple[list[str], str, list[str], float]:
        """Parse CRITICAL STEPS / RESULT / REFERENCES / CONFIDENCE sections.

        The parser is forgiving: if the expected section headers are absent it
        treats the whole reply as the result, mirroring how triage tolerates
        loose model output. Confidence is clamped to 0.0-1.0 with a default on
        parse failure.
        """

        critical_steps: list[str] = []
        result_lines: list[str] = []
        references: list[str] = []
        confidence = _DEFAULT_CONFIDENCE
        section: str | None = None
        header_seen = False

        for raw_line in (content or "").splitlines():
            line = raw_line.strip()
            header = line.lower()
            if header.startswith("critical steps:"):
                section = "critical_steps"
                header_seen = True
                remainder = line[len("critical steps:"):].strip()
                if remainder:
                    critical_steps.append(remainder.lstrip("-*").strip())
                continue
            if header.startswith("result:"):
                section = "result"
                header_seen = True
                remainder = line[len("result:"):].strip()
                if remainder:
                    result_lines.append(remainder)
                continue
            if header.startswith("references:"):
                section = "references"
                header_seen = True
                continue
            if header.startswith("confidence:"):
                header_seen = True
                confidence = self._parse_confidence(line[len("confidence:"):])
                section = None
                continue

            if section == "critical_steps":
                cleaned = line.lstrip("-*").strip()
                if cleaned:
                    critical_steps.append(cleaned)
            elif section == "result":
                result_lines.append(line)
            elif section == "references":
                cleaned = line.lstrip("-*").strip()
                if cleaned:
                    references.append(cleaned)

        if not header_seen:
            return [], content.strip(), [], _DEFAULT_CONFIDENCE

        result = "\n".join(item for item in result_lines if item).strip()
        if not result:
            result = content.strip()
        return critical_steps, result, references, confidence

    def _parse_confidence(self, raw_value: str) -> float:
        """Parse and clamp a confidence value, defaulting like triage does."""

        match = re.search(r"[-+]?\d*\.?\d+", raw_value)
        if not match:
            return _DEFAULT_CONFIDENCE
        try:
            parsed = float(match.group(0))
        except ValueError:
            return _DEFAULT_CONFIDENCE
        return max(0.0, min(1.0, parsed))
