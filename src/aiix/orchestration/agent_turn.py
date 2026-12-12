"""Running one agent turn, as a unit that names what it needs.

This used to be a method on the Orchestrator, which meant creating *any* agent runtime
required the Orchestrator object — an `AgentRuntimeModule` is constructed with the turn
executor, so whoever makes agent runtimes had to have one. That is why startup recovery
could not rehydrate session hosts: it runs at the `build_application` layer, where no
Orchestrator exists.

Nothing here actually needed the Orchestrator. It needed session services, a way to
publish outbound events, a confirmation broker, and a way to name the session's agent.
Those are stated as constructor arguments, so the application context can build one.
"""

from __future__ import annotations

from typing import Any, Callable

from aiix.orchestration.event_contract import (
    AgentInstruction,
    Error,
    RunResponse,
    RuntimeControl,
    Source,
    build_workflow_package,
)
from aiix.orchestration.event_sink import GatewayEventSink
from aiix.orchestration.ports import InterfaceEndpoint, PortPackage, read_package
from aiix.runtime.cancellation import RunCancelled
from aiix.runtime.runtime_object import RuntimeInstruction


class AgentTurnExecutor:
    """Run one conversation turn to completion on a worker thread."""

    def __init__(
        self,
        *,
        session_service: Any,
        triage_service: Any,
        runtime_registry: Any,
        publish: Callable[[PortPackage], None],
        agent_runtime_id_for: Callable[[str], str | None] | None = None,
        should_run_initial_triage: Callable[[Any], bool] | None = None,
        session_updated_payload: Callable[..., Any] | None = None,
        main_agent: Callable[[Any], Any] | None = None,
        topic_service: Any | None = None,
    ) -> None:
        """Store the services and outbound route one turn needs."""

        self._session_service = session_service
        self._triage_service = triage_service
        self._runtime_registry = runtime_registry
        self._publish = publish
        self._agent_runtime_id_for = agent_runtime_id_for
        self._should_run_initial_triage = should_run_initial_triage or (lambda _s: False)
        self._session_updated_payload = session_updated_payload
        self._main_agent = main_agent
        self._topic_service = topic_service

    # -- Outbound ---------------------------------------------------------------

    def _reply(
        self,
        request: PortPackage,
        data_type: InterfaceEndpoint.PortDataType,
        payload: Any,
        session_id: str | None = None,
        final: bool | None = None,
    ) -> None:
        """Publish one outbound package correlated to its originating request."""

        self._publish(
            build_workflow_package(
                data_type,
                payload,
                source=Source.ORCHESTRATOR,
                signature=request.signature,
                session_id=session_id or request.session_id,
                final=data_type.closes_request if final is None else final,
            )
        )

    def _reject(self, request: PortPackage, message: str, code: str) -> None:
        """Publish one recoverable error against the originating request."""

        self._reply(
            request,
            InterfaceEndpoint.PortDataType.ERROR,
            Error(
                request_type=request.data_type.value,
                code=code,
                message=message,
                recoverable=True,
            ),
        )

    def emit_instruction_applied(self, instruction: RuntimeInstruction) -> None:
        """Complete the frontend lifecycle for one applied agent instruction."""

        self._emit_instruction_status(instruction, "applied")

    def emit_instruction_rejected(self, instruction: RuntimeInstruction) -> None:
        """Close one instruction lifecycle when its active turn is interrupted."""

        self._emit_instruction_status(instruction, "rejected")

    def _emit_instruction_status(
        self,
        instruction: RuntimeInstruction,
        status: str,
    ) -> None:
        """Emit one terminal frontend instruction lifecycle state."""

        _data_type, payload = read_package(instruction.payload)
        request = payload.get("request")
        if not isinstance(request, PortPackage) or not request.session_id:
            return
        if bool(payload.get("runtime_control")):
            self._reply(
                request,
                InterfaceEndpoint.PortDataType.RUNTIME_CONTROL,
                RuntimeControl(
                    action="instruction",
                    runtime_id=str(payload.get("runtime_id") or ""),
                    status=status,
                    message=f"Instruction {status}.",
                ),
                session_id=request.session_id,
                # `applied` and `rejected` are both the end of this instruction.
                final=True,
            )
            return
        runtime_id = (
            self._agent_runtime_id_for(request.session_id)
            if self._agent_runtime_id_for is not None
            else None
        )
        if not runtime_id:
            return
        self._reply(
            request,
            InterfaceEndpoint.PortDataType.AGENT_INSTRUCTION,
            AgentInstruction(status=status, runtime_id=runtime_id),
            session_id=request.session_id,
            final=True,
        )

    def _run_initial_triage(
        self,
        session_id: str,
        content: str,
        sink: GatewayEventSink,
    ) -> None:
        """Classify a new session and emit the resulting metadata update."""

        if self._main_agent is None or self._session_updated_payload is None:
            return
        session = self._session_service.get_session(session_id)
        main_agent = self._main_agent(session)
        decision = self._triage_service.triage_first_message(
            user_message=content,
            session_config=self._session_service.get_agent_config(
                session_id,
                main_agent.runtime_id,
            ),
        )
        session = self._session_service.apply_triage_result(
            session_id=session_id,
            title=decision.session_title,
            triage_config={
                "agent_area": decision.area,
            },
        )
        # Triage and topic classification are complementary, not redundant: triage
        # names the session and picks the area, and in topic mode it additionally
        # seeds node #1 covering the transcript so far. The stage-1 skip rule keeps
        # turn one to a single inference.
        if (
            self._topic_service is not None
            and self._session_service.session_agent_engine(session)
            == "topic_context_engine"
        ):
            self._topic_service.ensure_seeded(
                session_id,
                title=decision.session_title,
                abstract=content.strip()[:240],
                origin="triage",
            )
        sink.emit(
            InterfaceEndpoint.PortDataType.SESSION_UPDATED,
            self._session_updated_payload(
                session,
                session.session_metadata,
                title_source="triage",
            ),
            session_id,
        )

    # -- The turn ---------------------------------------------------------------

    def __call__(
        self,
        agent_engine: Any,
        runtime_context: Any,
        payload: Any,
    ) -> None:
        """Run one conversation turn.

        The session config is whatever was stored at session creation; this path
        never overrides it, so the runtime just runs the message against it.
        """

        request = payload.request
        session_id = payload.session_id
        content = payload.content
        sink = GatewayEventSink(
            request.signature,
            cancellation=runtime_context.cancellation,
            publish=self._publish,
        )
        if getattr(payload, "mode", "message") == "compact":
            self._compact(agent_engine, runtime_context, payload, sink)
            return
        recovery_started = False
        recovery_status = "failed"
        result = None
        try:
            session = self._session_service.get_session(session_id)
            self._session_service.begin_turn_recovery(
                session_id,
                runtime_context.runtime_id,
                runtime_context.key.signature,
                request.signature,
            )
            recovery_started = True
            if payload.origin == "user" and self._should_run_initial_triage(session):
                self._run_initial_triage(session_id, content, sink)

            result = agent_engine.run_message(
                session_id=session_id,
                user_message=content,
                event_sink=sink,
                cancellation=runtime_context.cancellation,
                frontend_signature=request.signature,
                runtime_id=runtime_context.runtime_id,
                turn_signature=runtime_context.key.signature,
                instruction_source=runtime_context.drain_instructions,
                instruction_applied=self.emit_instruction_applied,
                instruction_rejected=self.emit_instruction_rejected,
                request_controller=runtime_context.requests,
                conduit=runtime_context.conduit,
                input_role=payload.role,
                input_origin=payload.origin,
                input_info_id=payload.info_id,
            )

            # Settle the old inbox before publishing a terminal response. A
            # frontend may immediately submit the next input while recovery
            # bookkeeping still holds this operation. Leave it for the wake turn.
            self._retire_inbox(runtime_context)
            updated = self._session_service.get_session(result.session_id)
            if result.status == "interrupted":
                recovery_status = "interrupted"
                # The runtime already emitted the interrupted run status while
                # unwinding; close out the request so a client waiting on this turn
                # does not hang.
                self._emit_close(sink, updated, result, mode="interrupted")
                return

            if result.status == "yielded":
                recovery_status = "completed"
                self._emit_close(sink, updated, result, mode="yielded")
                return

            recovery_status = "completed"
            self._emit_close(sink, updated, result, mode=None)
        except Exception as exc:  # noqa: BLE001
            if result is None:
                self._retire_inbox(runtime_context)
            self._reject(request, str(exc), code="REQUEST_FAILED")
        finally:
            if recovery_started:
                try:
                    self._session_service.finish_turn_recovery(
                        session_id,
                        runtime_context.key.signature,
                        recovery_status,
                    )
                except Exception:  # noqa: BLE001
                    pass
            if result is not None:
                for callback in result.after_yield:
                    callback()

    def _compact(
        self,
        agent_engine: Any,
        runtime_context: Any,
        payload: Any,
        sink: GatewayEventSink,
    ) -> None:
        """Run one manual compaction and close its request with what it did.

        Nothing is appended to the transcript, so there is no turn recovery to
        record. Leave queued input in the runtime inbox so operation retirement
        wakes a turn to apply it, including when compaction is interrupted.
        """

        request = payload.request
        try:
            result = agent_engine.compact_now(
                session_id=payload.session_id,
                runtime_id=runtime_context.runtime_id,
                signature=runtime_context.key.signature,
                event_sink=sink,
                cancellation=runtime_context.cancellation,
            )
            if result is None:
                text = "Nothing to compact yet."
            else:
                text = (
                    f"Context compacted: about {result.estimate_before} -> "
                    f"{result.estimate_after} tokens."
                )
            response = RunResponse(content=text, mode="compacted")
        except RunCancelled:
            response = RunResponse(content="", mode="interrupted")
        except Exception as exc:  # noqa: BLE001
            self._reject(request, str(exc), code="REQUEST_FAILED")
            return
        if self._session_updated_payload is not None:
            session = self._session_service.get_session(payload.session_id)
            sink.emit(
                InterfaceEndpoint.PortDataType.SESSION_UPDATED,
                self._session_updated_payload(session, session.session_metadata),
                payload.session_id,
            )
        sink.emit(InterfaceEndpoint.PortDataType.RUN_RESPONSE, response, payload.session_id)

    def _emit_close(
        self,
        sink: GatewayEventSink,
        session: Any,
        result: Any,
        *,
        mode: str | None,
    ) -> None:
        """Emit the session update and the run response that end one turn."""

        if self._session_updated_payload is not None:
            sink.emit(
                InterfaceEndpoint.PortDataType.SESSION_UPDATED,
                self._session_updated_payload(session, result.session_metadata),
                result.session_id,
            )
        sink.emit(
            InterfaceEndpoint.PortDataType.RUN_RESPONSE,
            RunResponse(
                content="" if mode == "yielded" else result.response_text,
                **({"mode": mode} if mode else {}),
            ),
            result.session_id,
        )

    def _retire_inbox(self, runtime_context: Any) -> None:
        """Settle whatever arrived after the turn's last safe checkpoint.

        An instruction accepted after that point cannot silently remain in the
        frontend's in-flight set once this turn is terminal — but only a
        frontend-originated one has a caller waiting. Anything else (a runtime
        reporting through a port) belongs to the inbox: re-queuing it wakes a fresh
        turn instead of discarding the report.
        """

        requeue: list[RuntimeInstruction] = []
        for instruction in runtime_context.drain_instructions():
            _data_type, data = read_package(instruction.payload)
            if isinstance(data.get("request"), PortPackage):
                self.emit_instruction_rejected(instruction)
            else:
                requeue.append(instruction)
        owner = (
            self._runtime_registry.get(runtime_context.runtime_id)
            if self._runtime_registry is not None
            else None
        )
        for instruction in requeue:
            if owner is None:
                break
            try:
                owner.queue_instruction(instruction)
            except Exception:  # noqa: BLE001
                pass
