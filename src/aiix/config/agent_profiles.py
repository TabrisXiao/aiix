"""Agent profile registry for first-turn triage."""

from __future__ import annotations

import json
from dataclasses import dataclass
from importlib import resources

from aiix.config.prompt_collection import PromptCollection


@dataclass(slots=True)
class AgentProfile:
    """Describe one triage-selectable agent profile."""

    name: str
    description: str
    instruction_names: list[str]


class AgentProfileRegistryError(ValueError):
    """Raised when agent profile configuration is invalid."""


class AgentProfileRegistry:
    """Load and validate triage-selectable agent profiles.

    Profiles are internal backend assets. Triage selects one profile, and the
    resulting instruction chain is then handed to agentic context engineering.
    """

    def __init__(self, prompt_collection: PromptCollection | None = None) -> None:
        """Store the prompt collection used to validate profile instructions."""

        self._prompt_collection = prompt_collection or PromptCollection()

    def load_profiles(self) -> list[AgentProfile]:
        """Load all configured agent profiles in file order."""

        resource = resources.files("aiix.config").joinpath("agent_profiles.json")
        with resource.open("r", encoding="utf-8") as handle:
            payload = json.load(handle)

        if not isinstance(payload, list):
            raise AgentProfileRegistryError("Agent profile config must be a list.")

        profiles: list[AgentProfile] = []
        for item in payload:
            if not isinstance(item, dict):
                raise AgentProfileRegistryError("Each agent profile must be an object.")
            name = str(item.get("name", "")).strip()
            description = str(item.get("description", "")).strip()
            instruction_names = item.get("instruction_names", [])
            if not name:
                raise AgentProfileRegistryError("Agent profile name must not be empty.")
            if not description:
                raise AgentProfileRegistryError(f"Agent profile '{name}' must have a description.")
            if not isinstance(instruction_names, list) or not all(
                isinstance(entry, str) and entry.strip() for entry in instruction_names
            ):
                raise AgentProfileRegistryError(
                    f"Agent profile '{name}' must provide instruction_names as a list of strings."
                )
            normalized_instruction_names = [entry.strip() for entry in instruction_names]
            for instruction_name in normalized_instruction_names:
                self._prompt_collection.load_prompt(instruction_name)
            profiles.append(
                AgentProfile(
                    name=name,
                    description=description,
                    instruction_names=normalized_instruction_names,
                )
            )

        if not profiles:
            raise AgentProfileRegistryError("At least one agent profile must be configured.")
        return profiles

    def list_profiles(self) -> list[AgentProfile]:
        """Return all configured profiles."""

        return self.load_profiles()

    def get_profile(self, name: str) -> AgentProfile:
        """Return one profile by its stable name."""

        for profile in self.load_profiles():
            if profile.name == name:
                return profile
        raise AgentProfileRegistryError(f"Unknown agent profile: {name}")

    def get_default_profile(self) -> AgentProfile:
        """Return the first configured profile as the default fallback."""

        return self.load_profiles()[0]
