"""Canonical working-area registry for main agents and subagents."""

from __future__ import annotations

import json
from collections.abc import Iterable
from dataclasses import dataclass
from importlib import resources
from typing import Any, TypeVar

from aiix.config.prompt_collection import PromptCollection

MAIN_AGENT_AUDIENCE = "main"
SUBAGENT_AUDIENCE = "subagent"
_SUPPORTED_AUDIENCES = {MAIN_AGENT_AUDIENCE, SUBAGENT_AUDIENCE}


@dataclass(frozen=True, slots=True)
class AgentArea:
    """Describe one working direction available to an agent audience."""

    name: str
    description: str
    prompt_name: str
    audiences: frozenset[str]
    tool_groups: frozenset[str]
    max_iterations: int | None = None
    summary_budget: int | None = None
    # The feature module that contributed this area; None for core areas.
    module_id: str | None = None
    exclude_tools: frozenset[str] = frozenset()
    allow_memory_context: bool = False
    allow_memory_reports: bool = False


class AgentAreaRegistryError(ValueError):
    """Raised when working-area configuration is invalid."""


_ToolDefinitionT = TypeVar("_ToolDefinitionT", bound=Any)


def select_area_tools(
    definitions: Iterable[_ToolDefinitionT],
    area: AgentArea,
) -> list[_ToolDefinitionT]:
    """Narrow a registry's definitions to the groups one working area advertises.

    The live runtime and the context dump both resolve their tool surface through
    this function, so a dump cannot report a roster the model was never shown.
    """

    return [item for item in definitions if item.tool_group in area.tool_groups and item.name not in area.exclude_tools]


class AgentAreaRegistry:
    """Load and validate the canonical agent working-area catalog."""

    def __init__(self, prompt_collection: PromptCollection | None = None) -> None:
        self._prompt_collection = prompt_collection or PromptCollection()
        self._module_areas: list[AgentArea] = []

    @property
    def prompt_collection(self) -> PromptCollection:
        return self._prompt_collection

    def register_module_areas(self, contributions: Iterable[Any]) -> None:
        """Add areas declared by enabled feature modules after core areas.

        Each contribution supplies its prompt text, which is registered under the
        area's `module:` prompt name. A module area cannot shadow a core area.
        """

        core_names = {area.name for area in self._load_core_areas()}
        added: list[AgentArea] = []
        seen = {area.name for area in self._module_areas}
        for item in contributions:
            name = str(item.name)
            if name in core_names or name in seen:
                raise AgentAreaRegistryError(
                    f"Module area '{name}' duplicates an existing area."
                )
            self._prompt_collection.register_prompt(item.prompt_name, item.prompt)
            audiences = frozenset(item.audiences)
            subagent = SUBAGENT_AUDIENCE in audiences
            added.append(
                AgentArea(
                    name=name,
                    description=str(item.description),
                    prompt_name=item.prompt_name,
                    audiences=audiences,
                    tool_groups=frozenset(item.tool_groups),
                    exclude_tools=item.exclude_tools,
                    allow_memory_context=item.allow_memory_context,
                    allow_memory_reports=item.allow_memory_reports,
                    max_iterations=int(item.max_iterations) if subagent else None,
                    summary_budget=int(item.summary_budget) if subagent else None,
                    module_id=str(item.module_id),
                )
            )
            seen.add(name)
        self._module_areas.extend(added)

    def load_areas(self) -> list[AgentArea]:
        """Return core areas in file order, then module areas in module order."""

        return [*self._load_core_areas(), *self._module_areas]

    def _load_core_areas(self) -> list[AgentArea]:
        """Load every bundled core area in stable file order."""

        resource = resources.files("aiix.config").joinpath("agent_areas.json")
        with resource.open("r", encoding="utf-8") as handle:
            payload = json.load(handle)
        if not isinstance(payload, list):
            raise AgentAreaRegistryError("Agent area config must be a list.")

        areas: list[AgentArea] = []
        seen: set[str] = set()
        for item in payload:
            if not isinstance(item, dict):
                raise AgentAreaRegistryError("Each agent area must be an object.")
            name = str(item.get("name", "")).strip()
            description = str(item.get("description", "")).strip()
            prompt_name = str(item.get("prompt_name", "")).strip()
            raw_audiences = item.get("audiences", [])
            raw_tool_groups = item.get("tool_groups", ["local"])
            if not name:
                raise AgentAreaRegistryError("Agent area name must not be empty.")
            if name in seen:
                raise AgentAreaRegistryError(f"Duplicate agent area: {name}")
            if not description:
                raise AgentAreaRegistryError(
                    f"Agent area '{name}' must have a description."
                )
            if not prompt_name:
                raise AgentAreaRegistryError(
                    f"Agent area '{name}' must name a working-area prompt."
                )
            if not isinstance(raw_audiences, list) or not raw_audiences:
                raise AgentAreaRegistryError(
                    f"Agent area '{name}' must provide at least one audience."
                )
            if not isinstance(raw_tool_groups, list) or not raw_tool_groups:
                raise AgentAreaRegistryError(
                    f"Agent area '{name}' must provide at least one tool group."
                )
            tool_groups = frozenset(
                str(value).strip() for value in raw_tool_groups
            )
            if "" in tool_groups:
                raise AgentAreaRegistryError(
                    f"Agent area '{name}' has an empty tool group."
                )
            audiences = frozenset(str(value).strip() for value in raw_audiences)
            if len(audiences) != 1 or not audiences <= _SUPPORTED_AUDIENCES or "" in audiences:
                raise AgentAreaRegistryError(
                    f"Agent area '{name}' has unsupported audiences."
                )
            self._prompt_collection.load_prompt(prompt_name)

            max_iterations = None
            summary_budget = None
            if SUBAGENT_AUDIENCE in audiences:
                max_iterations = self._positive_int(
                    name, "max_iterations", item.get("max_iterations", 12)
                )
                summary_budget = self._positive_int(
                    name, "summary_budget", item.get("summary_budget", 2000)
                )
            areas.append(
                AgentArea(
                    name=name,
                    description=description,
                    prompt_name=prompt_name,
                    audiences=audiences,
                    tool_groups=tool_groups,
                    exclude_tools=frozenset(item.get("exclude_tools", [])),
                    max_iterations=max_iterations,
                    summary_budget=summary_budget,
                )
            )
            seen.add(name)

        if not areas:
            raise AgentAreaRegistryError("At least one agent area must be configured.")
        if not any(MAIN_AGENT_AUDIENCE in area.audiences for area in areas):
            raise AgentAreaRegistryError("At least one main-agent area is required.")
        return areas

    def list_areas(self, audience: str | None = None) -> list[AgentArea]:
        """Return all areas, optionally limited to one agent audience."""

        if audience is None:
            return self.load_areas()
        if audience not in _SUPPORTED_AUDIENCES:
            raise AgentAreaRegistryError(f"Unsupported agent audience: {audience}")
        return [area for area in self.load_areas() if audience in area.audiences]

    def get_area(self, name: str, audience: str | None = None) -> AgentArea:
        """Resolve one area and optionally verify that an audience may use it."""

        for area in self.load_areas():
            if area.name != name:
                continue
            if audience is not None and audience not in area.audiences:
                raise AgentAreaRegistryError(
                    f"Agent area '{name}' is unavailable to audience '{audience}'."
                )
            return area
        raise AgentAreaRegistryError(f"Unknown agent area: {name}")

    def get_default_area(self, audience: str = MAIN_AGENT_AUDIENCE) -> AgentArea:
        """Return the first configured area available to an audience."""

        areas = self.list_areas(audience)
        if not areas:
            raise AgentAreaRegistryError(
                f"No agent areas are configured for audience '{audience}'."
            )
        return areas[0]

    @staticmethod
    def _positive_int(area: str, field_name: str, value: object) -> int:
        try:
            parsed = int(value)
        except (TypeError, ValueError) as exc:
            raise AgentAreaRegistryError(
                f"Agent area '{area}' field '{field_name}' must be an integer."
            ) from exc
        if parsed < 1:
            raise AgentAreaRegistryError(
                f"Agent area '{area}' field '{field_name}' must be at least 1."
            )
        return parsed
