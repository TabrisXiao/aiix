"""Subagent profile registry for delegated investigation agents."""

from __future__ import annotations

import json
from dataclasses import dataclass
from importlib import resources

from aiix.config.prompt_collection import PromptCollection


@dataclass(slots=True)
class SubagentProfile:
    """Describe one delegate-selectable subagent type."""

    subagent_type: str
    description: str
    instruction_names: list[str]
    max_iterations: int
    summary_budget: int


class SubagentProfileRegistryError(ValueError):
    """Raised when subagent profile configuration is invalid."""


class SubagentProfileRegistry:
    """Load and validate the fixed list of delegate-selectable subagent types.

    Subagent profiles are internal backend assets. The delegate tool exposes the
    available types to the major agent, and the subagent runner uses the matching
    profile to seed an isolated investigation loop.
    """

    def __init__(self, prompt_collection: PromptCollection | None = None) -> None:
        """Store the prompt collection used to validate profile instructions."""

        self._prompt_collection = prompt_collection or PromptCollection()

    def load_profiles(self) -> list[SubagentProfile]:
        """Load all configured subagent profiles in file order."""

        resource = resources.files("aiix.config").joinpath("subagent_profiles.json")
        with resource.open("r", encoding="utf-8") as handle:
            payload = json.load(handle)

        if not isinstance(payload, list):
            raise SubagentProfileRegistryError("Subagent profile config must be a list.")

        profiles: list[SubagentProfile] = []
        for item in payload:
            if not isinstance(item, dict):
                raise SubagentProfileRegistryError("Each subagent profile must be an object.")
            subagent_type = str(item.get("subagent_type", "")).strip()
            description = str(item.get("description", "")).strip()
            instruction_names = item.get("instruction_names", [])
            if not subagent_type:
                raise SubagentProfileRegistryError("Subagent profile type must not be empty.")
            if not description:
                raise SubagentProfileRegistryError(
                    f"Subagent profile '{subagent_type}' must have a description."
                )
            if not isinstance(instruction_names, list) or not all(
                isinstance(entry, str) and entry.strip() for entry in instruction_names
            ):
                raise SubagentProfileRegistryError(
                    f"Subagent profile '{subagent_type}' must provide instruction_names as a list of strings."
                )
            normalized_instruction_names = [entry.strip() for entry in instruction_names]
            for instruction_name in normalized_instruction_names:
                self._prompt_collection.load_prompt(instruction_name)

            max_iterations = self._coerce_positive_int(
                subagent_type, "max_iterations", item.get("max_iterations", 12)
            )
            summary_budget = self._coerce_positive_int(
                subagent_type, "summary_budget", item.get("summary_budget", 2000)
            )
            profiles.append(
                SubagentProfile(
                    subagent_type=subagent_type,
                    description=description,
                    instruction_names=normalized_instruction_names,
                    max_iterations=max_iterations,
                    summary_budget=summary_budget,
                )
            )

        if not profiles:
            raise SubagentProfileRegistryError("At least one subagent profile must be configured.")
        return profiles

    def list_profiles(self) -> list[SubagentProfile]:
        """Return all configured subagent profiles."""

        return self.load_profiles()

    def get_profile(self, subagent_type: str) -> SubagentProfile:
        """Return one profile by its stable type name or raise a clear error."""

        for profile in self.load_profiles():
            if profile.subagent_type == subagent_type:
                return profile
        raise SubagentProfileRegistryError(f"Unknown subagent type: {subagent_type}")

    def _coerce_positive_int(self, subagent_type: str, field_name: str, value: object) -> int:
        """Validate one positive integer config field for a subagent profile."""

        try:
            parsed = int(value)
        except (TypeError, ValueError) as exc:
            raise SubagentProfileRegistryError(
                f"Subagent profile '{subagent_type}' field '{field_name}' must be an integer."
            ) from exc
        if parsed < 1:
            raise SubagentProfileRegistryError(
                f"Subagent profile '{subagent_type}' field '{field_name}' must be at least 1."
            )
        return parsed
