"""First-turn triage for selecting an agent profile and session title."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any, Protocol

from aiix.config.agent_profiles import AgentProfile, AgentProfileRegistry
from aiix.config.prompt_collection import PromptCollection
from aiix.runtime.model_gateway import ModelGateway, ModelMessage


@dataclass(slots=True)
class TriageDecision:
    """Describe the selected profile for a new session."""

    category: str
    instruction_names: list[str]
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
        """Select an agent profile and title for a new or unclassified session."""


class AgentTriageService:
    """Run first-turn triage with model-backed parsing and heuristic fallback.

    The service prefers a small internal model call so category selection can
    evolve with the prompt collection and profile list. If that model call is
    unavailable or returns invalid output, the service falls back to simple
    heuristics so the session can still proceed.
    """

    def __init__(
        self,
        model_gateway: ModelGateway,
        profile_registry: AgentProfileRegistry,
        prompt_collection: PromptCollection | None = None,
    ) -> None:
        """Store the dependencies used to classify first-turn requests."""

        self._model_gateway = model_gateway
        self._profile_registry = profile_registry
        self._prompt_collection = prompt_collection or PromptCollection()

    def triage_first_message(
        self,
        user_message: str,
        session_config: dict[str, Any],
    ) -> TriageDecision:
        """Select one profile for the initial user message.

        The prototype keeps this step internal and lightweight. The user should
        experience the session as if the chosen specialist agent handled the
        first message from the beginning.
        """

        profiles = self._profile_registry.list_profiles()
        model_decision = self._triage_with_model(
            user_message=user_message,
            session_config=session_config,
            profiles=profiles,
        )
        if model_decision is not None:
            return model_decision
        return self._triage_with_heuristics(user_message, profiles)

    def _triage_with_model(
        self,
        user_message: str,
        session_config: dict[str, Any],
        profiles: list[AgentProfile],
    ) -> TriageDecision | None:
        """Try model-backed triage and return `None` on any recoverable failure."""

        provider = str(session_config.get("provider", "openai"))
        if provider != "openai":
            return None

        category_list = "\n".join(
            f"- {profile.name}: {profile.description}"
            for profile in profiles
        )
        triage_user_prompt = (
            "Candidate categories:\n"
            f"{category_list}\n\n"
            "First user message:\n"
            f"{user_message}"
        )

        try:
            response = self._model_gateway.complete(
                messages=[ModelMessage(role="user", content=triage_user_prompt)],
                tools=[],
                system_prompt=self._prompt_collection.assemble_prompt_chain(["triage_router"]),
                model=str(session_config.get("model", "")) or None,
                secret_name=str(session_config.get("secret_name", "")) or None,
            )
        except Exception:
            return None

        return self._parse_model_decision(response.content, profiles)

    def _parse_model_decision(
        self,
        raw_content: str,
        profiles: list[AgentProfile],
    ) -> TriageDecision | None:
        """Parse model output into a validated triage decision."""

        if not raw_content.strip():
            return None

        payload = self._extract_json_object(raw_content)
        if payload is None:
            return None

        category = payload.get("category")
        session_title = payload.get("session_title")
        confidence = payload.get("confidence", 0.5)
        if not isinstance(category, str) or not category.strip():
            return None
        if not isinstance(session_title, str) or not session_title.strip():
            return None
        try:
            parsed_confidence = float(confidence)
        except (TypeError, ValueError):
            parsed_confidence = 0.5

        profile_map = {profile.name: profile for profile in profiles}
        selected_profile = profile_map.get(category.strip())
        if selected_profile is None:
            return None

        return TriageDecision(
            category=selected_profile.name,
            instruction_names=list(selected_profile.instruction_names),
            session_title=self._normalize_title(session_title),
            confidence=max(0.0, min(1.0, parsed_confidence)),
            source="model",
        )

    def _triage_with_heuristics(
        self,
        user_message: str,
        profiles: list[AgentProfile],
    ) -> TriageDecision:
        """Fallback classification using simple keyword rules."""

        normalized_message = user_message.lower()
        selected_category = "general_assistant"

        coding_keywords = {
            "code", "python", "bug", "debug", "stacktrace", "repo", "function",
            "class", "api", "backend", "frontend", "compile", "test", "cli",
            "shell", "script", "terminal",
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
            selected_category = "coding_assistant"
        elif any(keyword in normalized_message for keyword in research_keywords):
            selected_category = "research_assistant"
        elif any(keyword in normalized_message for keyword in task_keywords):
            selected_category = "task_execution_assistant"

        profile_map = {profile.name: profile for profile in profiles}
        selected_profile = profile_map.get(selected_category) or profiles[0]
        return TriageDecision(
            category=selected_profile.name,
            instruction_names=list(selected_profile.instruction_names),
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
