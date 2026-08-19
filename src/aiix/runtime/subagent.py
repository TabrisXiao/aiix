"""Subagent wrapper for delegated, context-isolated specialist work.

Rather than re-implementing the model/tool loop, a subagent reuses the normal
`AgentRuntime`. This wrapper only does the subagent-specific work around that
runtime:

- resolve the requested subagent profile
- turn the profile into an independently configured nested agent
- drive a dedicated (`shell_command` + `apply_patch`) `AgentRuntime` on that agent
- parse the final assistant reply into a structured `SubagentResult`

Because the runtime is reused, every major-agent capability (context assembly,
the tool loop, lifecycle events, the tool policy, the injected environment brief)
applies to subagents automatically. Subagent behavior is customized purely by the
profile/config handed to the runtime, not by a separate execution path.

Isolation of the major context still holds: each agent owns a separate transcript
inside the shared session. Only the compact delegation record and parsed feedback
cross back through the delegate tool.
"""

from __future__ import annotations

import json
import re
import threading
from dataclasses import dataclass, field
from typing import Callable

from aiix.orchestration.session_service import SessionService
from aiix.config.subagent_profiles import SubagentProfile, SubagentProfileRegistry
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


@dataclass(slots=True)
class SubagentResult:
    """Capture the terminal result produced inside a subagent runtime."""

    subagent_type: str
    success: bool
    result: str
    runtime_id: str | None = None
    critical_steps: list[str] = field(default_factory=list)
    references: list[str] = field(default_factory=list)
    confidence: float = 0.0
    tool_calls: int = 0
    error: str | None = None


@dataclass(slots=True)
class SubagentStart:
    """Return the immediate outcome of starting one asynchronous subagent."""

    subagent_type: str
    success: bool
    runtime_id: str | None = None
    status: str = "failed"
    error: str | None = None
    # No `release` callable: the parent releases the subagent by sending it a
    # `proceed` package, addressed by `runtime_id`. A callable handed across runtimes
    # is exactly what a port replaces.


class SubagentService:
    """Run delegated subagents by reusing a dedicated `AgentRuntime`.

    The service owns profile resolution, nested-agent creation, the
    `signal.subagent.*` brackets, result parsing, and error handling. The actual
    inference loop belongs to the injected `subagent_runtime`.
    """

    def __init__(
        self,
        runtime_factory: Callable[[], AgentRuntime],
        session_service: SessionService,
        profile_registry: SubagentProfileRegistry,
        runtime_registry: RuntimeRegistry,
    ) -> None:
        """Store the runtime and services used to run subagents."""

        self._runtime_factory = runtime_factory
        self._session_service = session_service
        self._profile_registry = profile_registry
        self._runtime_registry = runtime_registry
        self._result_sink: BackgroundResultSink | None = None
        self._event_sink_factory: Callable[[str | None], RuntimeEventSink] | None = None
        # One gate per waiting subagent, released when its `proceed` package arrives.
        self._start_gates: dict[str, threading.Event] = {}
        self._gates_lock = threading.Lock()

    def _release_on_proceed(self, runtime_id: str) -> None:
        """Drain one subagent's inbox and let it run when the parent says so.

        The parent commits its transcript first, then sends `proceed`. Without that
        ordering a fast subagent could report completion before anything recorded that
        it started, leaving a result whose cause is not in the transcript.
        """

        from aiix.orchestration.ports import read_package

        runtime = self._runtime_registry.get(runtime_id)
        if runtime is None:
            return
        for instruction in runtime.drain_instructions():
            name, _data = read_package(instruction.payload)
            if name != "proceed":
                raise NotImplementedError(
                    f"Subagent runtime has no handler for package '{name}'."
                )
            with self._gates_lock:
                gate = self._start_gates.pop(runtime_id, None)
            if gate is not None:
                gate.set()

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

    def available_types(self) -> list[SubagentProfile]:
        """Return the configured subagent profiles for tool-schema generation."""

        return self._profile_registry.list_profiles()

    def start(
        self,
        subagent_type: str,
        task_name: str,
        task: str,
        context_hints: str | None,
        session_config: dict[str, object] | None,
        parent_session_id: str,
        source_runtime_id: str,
        parent_turn_signature: str,
        parent_tool_signature: str,
        request_id: str | None = None,
        origin_command_call_id: str | None = None,
        parent_runtime_id: str | None = None,
    ) -> SubagentStart:
        """Start one delegated subagent and return without waiting for completion."""

        # The subagent's own sink, built from the Orchestrator and correlated to the
        # request that asked for it — not the parent's object handed down.
        active_event_sink: RuntimeEventSink = (
            self._event_sink_factory(request_id)
            if self._event_sink_factory is not None
            else NullRuntimeEventSink()
        )
        try:
            profile = self._profile_registry.get_profile(subagent_type)
        except Exception as exc:  # noqa: BLE001
            return SubagentStart(
                subagent_type=subagent_type,
                success=False,
                error=str(exc),
            )

        signature = new_message_id("sig_subagent")
        runtime_id = new_message_id("runtime_subagent")
        agent_engine = self._runtime_factory()

        # A fresh agent inside the parent session carries its own prompt chain,
        # model settings, transcript, run history, and environment heads-up.
        subagent_config = self._build_subagent_config(profile, session_config)
        task_text = self._compose_task(task, context_hints)
        start_gate = threading.Event()
        with self._gates_lock:
            self._start_gates[runtime_id] = start_gate

        def _event_info(**overrides: object) -> SubagentEventInfo:
            base = {
                "parent_session_id": parent_session_id,
                "parent_turn_signature": parent_turn_signature,
                "parent_tool_signature": parent_tool_signature,
                "subagent_runtime_id": runtime_id,
                "subagent_type": profile.subagent_type,
                "task_name": task_name,
            }
            base.update(overrides)
            return SubagentEventInfo(**base)  # type: ignore[arg-type]

        def execute_subagent(
            engine: AgentRuntime,
            runtime_context: RuntimeOperationContext,
            _payload: object,
        ) -> SubagentResult:
            """Run and parse the isolated agent inside its one-shot wrapper."""

            # Wait for the parent to say it has committed. The signal crosses runtimes
            # as a `proceed` package; this Event is only how the arrival reaches this
            # thread, which is a detail inside one runtime rather than an interface.
            start_gate.wait()
            if runtime_context.is_cancelled():
                raise RuntimeError(
                    "Subagent was cancelled before its parent context committed."
                )
            run_result = engine.run_message(
                session_id=parent_session_id,
                user_message=task_text,
                event_sink=active_event_sink,
                cancellation=runtime_context.cancellation,
                request_id=request_id,
                runtime_id=runtime_context.runtime_id,
                turn_signature=runtime_context.key.signature,
                request_controller=runtime_context.requests,
                conduit=runtime_context.conduit,
            )
            if run_result.status != "completed":
                raise RuntimeError(f"Subagent run ended with status: {run_result.status}")
            critical_steps, result, references, confidence = self._parse_final_answer(
                run_result.response_text
            )
            return SubagentResult(
                subagent_type=profile.subagent_type,
                success=True,
                result=result[: profile.summary_budget],
                runtime_id=runtime_id,
                critical_steps=critical_steps,
                references=references,
                confidence=confidence,
                tool_calls=run_result.tool_call_count,
            )

        start_error: str | None = None
        try:
            runtime = self._runtime_registry.create(
                runtime_kind="subagent",
                session_id=parent_session_id,
                runtime_id=runtime_id,
                parent_runtime_id=parent_runtime_id,
                signature=signature,
                module=SubagentRuntimeModule(agent_engine, execute_subagent),
                persistent=False,
                admission_timeout=None,
            )
            runtime.set_inbox_pending_handler(self._release_on_proceed)
        except RuntimeAdmissionError as exc:
            agent_engine.stop()
            try:
                active_event_sink.on_subagent_failed(
                    _event_info(error=exc.admission.message)
                )
            except Exception:  # noqa: BLE001
                pass
            return SubagentStart(
                subagent_type=profile.subagent_type,
                success=False,
                runtime_id=runtime_id,
                error=exc.admission.message,
            )
        try:
            agent = self._session_service.create_agent(
                parent_session_id,
                agent_type=profile.subagent_type,
                agent_config=subagent_config,
                parent_runtime_id=source_runtime_id,
                task_name=task_name,
                runtime_id=runtime_id,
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
        except BaseException:
            runtime.request_cancel("subagent agent creation failed")
            self._runtime_registry.remove_terminal(runtime_id)
            raise
        def complete(result: SubagentResult) -> None:
            """Submit the terminal result as a fresh main-agent request."""

            try:
                active_event_sink.on_subagent_completed(
                    _event_info(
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
                profile.subagent_type,
                task_name,
                result,
                parent_tool_signature,
            )

        def fail(exc: BaseException) -> None:
            """Dispatch a transient failure without storing it in RuntimeRecord."""

            result = SubagentResult(
                subagent_type=profile.subagent_type,
                success=False,
                result="",
                runtime_id=runtime_id,
                error=str(exc),
            )
            try:
                active_event_sink.on_subagent_failed(_event_info(error=str(exc)))
            except Exception:  # noqa: BLE001
                pass
            self._submit_completion(
                parent_session_id,
                runtime_id,
                profile.subagent_type,
                task_name,
                result,
                parent_tool_signature,
            )
        try:
            started = runtime.start_operation(
                RuntimeOperationKey(
                    source_runtime_id=parent_runtime_id or "runtime_parent_unknown",
                    signature=signature,
                ),
                None,
                on_result=complete,
                on_error=fail,
                before_start=lambda: active_event_sink.on_subagent_started(
                    _event_info(task=task)
                ),
                thread_name=f"aiix-subagent-{runtime_id}",
                resource_claims=(
                    RuntimeResourceClaim("provider", agent.adapter_type),
                ),
                admission_timeout=None,
            )
        except Exception as exc:  # noqa: BLE001
            runtime.request_cancel("subagent start failed")
            start_error = str(exc)
            started = False
        if not started:
            return SubagentStart(
                subagent_type=profile.subagent_type,
                success=False,
                runtime_id=runtime_id,
                error=start_error or getattr(started, "message", "Subagent start failed."),
            )

        def remove_when_terminal() -> None:
            runtime.wait()
            self._runtime_registry.remove_terminal(runtime_id)

        threading.Thread(
            target=remove_when_terminal,
            name=f"aiix-subagent-cleanup-{runtime_id}",
            daemon=True,
        ).start()
        return SubagentStart(
            subagent_type=profile.subagent_type,
            success=True,
            runtime_id=runtime_id,
            status="running",
        )

    def _submit_completion(
        self,
        session_id: str,
        runtime_id: str,
        subagent_type: str,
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
            "subagent_type": subagent_type,
            "task_name": task_name,
            "result": "success" if result.success else "failed",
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
                runtime_id=runtime_id,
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
            )
        )

    def _build_subagent_config(
        self,
        profile: SubagentProfile,
        parent_config: dict[str, object] | None,
    ) -> dict[str, object]:
        """Turn a subagent profile into an isolated agent config override.

        Provider/model/credential settings are inherited from the parent agent so
        the subagent uses the same model access. Everything else comes from the
        profile, and memory layers are disabled so the subagent stays a pure,
        stateless worker.
        """

        config: dict[str, object] = {}
        if parent_config:
            config.update(
                {key: parent_config[key] for key in _INHERITED_CONFIG_KEYS if key in parent_config}
            )
        config.update(
            {
                "agent_category": profile.subagent_type,
                "instruction_names": list(profile.instruction_names),
                "user_system_prompt": "",
                "enable_session_memory": False,
                "enable_user_profile_memory": False,
                "enable_long_term_memory": False,
                "max_iterations": profile.max_iterations,
            }
        )
        return config

    def _compose_task(self, task: str, context_hints: str | None) -> str:
        """Combine the task with optional context hints into the seed message."""

        seed = task.strip()
        if context_hints and context_hints.strip():
            seed = f"{seed}\n\nContext hints:\n{context_hints.strip()}"
        return seed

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
