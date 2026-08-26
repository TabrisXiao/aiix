"""First-turn triage for selecting an agent working area and session title."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any, Protocol

from aiix.config.agent_areas import MAIN_AGENT_AUDIENCE, AgentArea, AgentAreaRegistry
from aiix.config.prompt_collection import PromptCollection
from aiix.runtime.model_gateway import ModelGateway, ModelMessage


@dataclass(slots=True)
class TriageDecision:
    """Describe the selected working area for a new session."""

    area: str
    session_title: str
    confidence: float
    source: str


class TriageService(Protocol):
    """Define the first-turn triage contract."""

    def triage_first_message(
        self,
        user_message: str,
        session_config: dict[str, Any],
    ) -> TriageDecision:
        """Select an agent area and title for a new or unclassified session."""


class AgentTriageService:
    """Run first-turn triage with model-backed parsing and heuristic fallback.

    The service prefers a small internal model call so area selection can evolve
    with the prompt collection and area list. If that model call is
    unavailable or returns invalid output, the service falls back to simple
    heuristics so the session can still proceed.
    """

    def __init__(
        self,
        model_gateway: ModelGateway,
        area_registry: AgentAreaRegistry,
        prompt_collection: PromptCollection | None = None,
    ) -> None:
        """Store the dependencies used to classify first-turn requests."""

        self._model_gateway = model_gateway
        self._area_registry = area_registry
        self._prompt_collection = prompt_collection or PromptCollection()

    def triage_first_message(
        self,
        user_message: str,
        session_config: dict[str, Any],
    ) -> TriageDecision:
        """Select one working area for the initial user message.

        The prototype keeps this step internal and lightweight. The user should
        experience the session as if the chosen specialist agent handled the
        first message from the beginning.
        """

        areas = self._area_registry.list_areas(MAIN_AGENT_AUDIENCE)
        model_decision = self._triage_with_model(
            user_message=user_message,
            session_config=session_config,
            areas=areas,
        )
        if model_decision is not None:
            return model_decision
        return self._triage_with_heuristics(user_message, areas)

    def _triage_with_model(
        self,
        user_message: str,
        session_config: dict[str, Any],
        areas: list[AgentArea],
    ) -> TriageDecision | None:
        """Try model-backed triage and return `None` on any recoverable failure."""

        area_list = "\n".join(
            f"- {area.name}: {area.description}"
            for area in areas
        )
        triage_user_prompt = (
            "Candidate working areas:\n"
            f"{area_list}\n\n"
            "First user message:\n"
            f"{user_message}"
        )

        try:
            response = self._model_gateway.complete_for_session(
                session_config=session_config,
                messages=[ModelMessage(role="user", content=triage_user_prompt)],
                tools=[],
                system_prompt=self._prompt_collection.assemble_prompt_chain(
                    ["internal/triage_router"]
                ),
            )
        except Exception:
            return None

        return self._parse_model_decision(response.content, areas)

    def _parse_model_decision(
        self,
        raw_content: str,
        areas: list[AgentArea],
    ) -> TriageDecision | None:
        """Parse model output into a validated triage decision."""

        if not raw_content.strip():
            return None

        payload = self._extract_json_object(raw_content)
        if payload is None:
            return None

        area_name = payload.get("area")
        session_title = payload.get("session_title")
        confidence = payload.get("confidence", 0.5)
        if not isinstance(area_name, str) or not area_name.strip():
            return None
        if not isinstance(session_title, str) or not session_title.strip():
            return None
        try:
            parsed_confidence = float(confidence)
        except (TypeError, ValueError):
            parsed_confidence = 0.5

        area_map = {area.name: area for area in areas}
        selected_area = area_map.get(area_name.strip())
        if selected_area is None:
            return None

        return TriageDecision(
            area=selected_area.name,
            session_title=self._normalize_title(session_title),
            confidence=max(0.0, min(1.0, parsed_confidence)),
            source="model",
        )

    def _triage_with_heuristics(
        self,
        user_message: str,
        areas: list[AgentArea],
    ) -> TriageDecision:
        """Fallback classification using simple keyword rules."""

        normalized_message = user_message.lower()
        selected_area_name = "general"

        coding_keywords = {
            "code", "python", "bug", "debug", "stacktrace", "repo", "function",
            "class", "api", "backend", "frontend", "compile", "test", "cli",
            "shell", "script", "terminal", "review", "pull request", "diff",
        }
        research_keywords = {
            "research", "compare", "summary", "summarize", "explain", "analysis",
            "why", "how", "tradeoff", "pros", "cons", "overview",
        }
        task_keywords = {
            "run", "execute", "check", "inspect", "list", "show", "open",
            "rename", "move", "delete", "create file", "os", "version",
        }

        if any(keyword in normalized_message for keyword in coding_keywords):
            selected_area_name = "code_review" if "review" in normalized_message else "software_engineering"
        elif any(keyword in normalized_message for keyword in research_keywords):
            selected_area_name = "research"
        elif any(keyword in normalized_message for keyword in task_keywords):
            selected_area_name = "local_operations"

        area_map = {area.name: area for area in areas}
        selected_area = area_map.get(selected_area_name) or areas[0]
        return TriageDecision(
            area=selected_area.name,
            session_title=self._derive_title(user_message),
            confidence=0.55,
            source="heuristic",
        )

    def _extract_json_object(self, raw_content: str) -> dict[str, Any] | None:
        """Extract the first JSON object from a model response."""

        stripped = raw_content.strip()
        if stripped.startswith("```"):
            fence_match = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", stripped, re.DOTALL)
            if fence_match:
                stripped = fence_match.group(1)

        candidate = stripped
        if not (candidate.startswith("{") and candidate.endswith("}")):
            object_match = re.search(r"(\{.*\})", stripped, re.DOTALL)
            if object_match:
                candidate = object_match.group(1)
            else:
                return None

        try:
            payload = json.loads(candidate)
        except json.JSONDecodeError:
            return None
        return payload if isinstance(payload, dict) else None

    def _derive_title(self, user_message: str) -> str:
        """Create a short title when model triage is unavailable."""

        cleaned = re.sub(r"\s+", " ", user_message.strip())
        cleaned = re.sub(r"[^\w\s-]", "", cleaned)
        if not cleaned:
            return "New Session"
        words = cleaned.split()
        return self._normalize_title(" ".join(words[:6]))

    def _normalize_title(self, title: str) -> str:
        """Normalize a proposed session title into a short usable string."""

        cleaned = re.sub(r"\s+", " ", title.strip())
        if not cleaned:
            return "New Session"
        if len(cleaned) > 80:
            return cleaned[:77].rstrip() + "..."
        return cleaned
