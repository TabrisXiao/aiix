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

import re
from dataclasses import dataclass, field

from aiix.orchestration.session_service import SessionService
from aiix.config.subagent_profiles import SubagentProfile, SubagentProfileRegistry
from aiix.runtime.agent import (
    AgentRuntime,
    NullRuntimeEventSink,
    RuntimeEventSink,
    SubagentEventInfo,
)
from aiix.runtime.cancellation import CancellationToken

_DEFAULT_CONFIDENCE = 0.5
_INHERITED_CONFIG_KEYS = ("model", "credential_name")


@dataclass(slots=True)
class SubagentResult:
    """Capture one delegated subagent result for the major agent."""

    subagent_type: str
    success: bool
    result: str
    agent_id: str | None = None
    critical_steps: list[str] = field(default_factory=list)
    references: list[str] = field(default_factory=list)
    confidence: float = 0.0
    tool_calls: int = 0
    error: str | None = None


class SubagentService:
    """Run delegated subagents by reusing a dedicated `AgentRuntime`.

    The service owns profile resolution, nested-agent creation, the
    `signal.subagent.*` brackets, result parsing, and error handling. The actual
    inference loop belongs to the injected `subagent_runtime`.
    """

    def __init__(
        self,
        subagent_runtime: AgentRuntime,
        session_service: SessionService,
        profile_registry: SubagentProfileRegistry,
    ) -> None:
        """Store the runtime and services used to run subagents."""

        self._subagent_runtime = subagent_runtime
        self._session_service = session_service
        self._profile_registry = profile_registry

    def available_types(self) -> list[SubagentProfile]:
        """Return the configured subagent profiles for tool-schema generation."""

        return self._profile_registry.list_profiles()

    def run(
        self,
        subagent_type: str,
        task_name: str,
        task: str,
        context_hints: str | None,
        session_config: dict[str, object] | None,
        event_sink: RuntimeEventSink | None,
        parent_session_id: str,
        parent_agent_id: str,
        parent_run_id: str,
        parent_tool_call_id: str,
        cancellation: CancellationToken | None = None,
        request_id: str | None = None,
        origin_command_call_id: str | None = None,
    ) -> SubagentResult:
        """Run one delegated subagent and emit start/complete/failure brackets.

        The parent run's `cancellation` token is passed through so interrupting
        the major run also unwinds any in-flight subagent work at its next
        checkpoint. `request_id` is the parent gateway request; threading it keeps
        the subagent's own tool-exec requests correlated to the same run.
        """

        active_event_sink = event_sink or NullRuntimeEventSink()
        try:
            profile = self._profile_registry.get_profile(subagent_type)
        except Exception as exc:  # noqa: BLE001
            return SubagentResult(
                subagent_type=subagent_type,
                success=False,
                result="",
                error=str(exc),
            )

        # A fresh agent inside the parent session carries its own prompt chain,
        # model settings, transcript, run history, and environment heads-up.
        subagent_config = self._build_subagent_config(profile, session_config)
        agent = self._session_service.create_agent(
            parent_session_id,
            agent_type=profile.subagent_type,
            agent_config=subagent_config,
            parent_agent_id=parent_agent_id,
            task_name=task_name,
            metadata=(
                {
                    "created_by": {
                        "kind": "command_tool_call",
                        "command_call_id": origin_command_call_id,
                    }
                }
                if origin_command_call_id
                else None
            ),
        )
        task_text = self._compose_task(task, context_hints)

        def _event_info(**overrides: object) -> SubagentEventInfo:
            base = {
                "parent_session_id": parent_session_id,
                "parent_run_id": parent_run_id,
                "parent_tool_call_id": parent_tool_call_id,
                "subagent_agent_id": agent.agent_id,
                "subagent_type": profile.subagent_type,
                "task_name": task_name,
            }
            base.update(overrides)
            return SubagentEventInfo(**base)  # type: ignore[arg-type]

        active_event_sink.on_subagent_started(_event_info(task=task))

        try:
            run_result = self._subagent_runtime.run_message(
                session_id=parent_session_id,
                agent_id=agent.agent_id,
                user_message=task_text,
                event_sink=active_event_sink,
                cancellation=cancellation,
                request_id=request_id,
            )
        except Exception as exc:  # noqa: BLE001
            active_event_sink.on_subagent_failed(_event_info(error=str(exc)))
            return SubagentResult(
                subagent_type=profile.subagent_type,
                success=False,
                result="",
                agent_id=agent.agent_id,
                error=str(exc),
            )

        critical_steps, result, references, confidence = self._parse_final_answer(
            run_result.response_text
        )
        active_event_sink.on_subagent_completed(
            _event_info(
                tool_calls=run_result.tool_call_count,
                reference_count=len(references),
                confidence=confidence,
            )
        )
        return SubagentResult(
            subagent_type=profile.subagent_type,
            success=True,
            result=result[: profile.summary_budget],
            agent_id=agent.agent_id,
            critical_steps=critical_steps,
            references=references,
            confidence=confidence,
            tool_calls=run_result.tool_call_count,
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
            # Accept the previous response contract for stored/custom prompts.
            if header.startswith("summary:"):
                section = "result"
                header_seen = True
                remainder = line[len("summary:"):].strip()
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
