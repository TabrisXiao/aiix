"""Stable developer-facing contracts for optional AIIX feature modules."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from aiix.domain.context_graph import PromptPart
from aiix.domain.inference import (
    CanonicalMessage,
    InferenceOrigin,
    InferenceTarget,
)
from aiix.runtime.runtime_object import RuntimeInstruction, RuntimeModule, RuntimeObject
from aiix.runtime.tool_registry import (
    ToolDefinition,
    ToolExecutionContext,
    ToolResult,
)


class ToolAudience(str, Enum):
    """Select which existing AIIX surfaces receive a contributed tool."""

    MAIN_AGENT = "main_agent"
    SUBAGENT = "subagent"
    DIRECT = "direct"


@dataclass(slots=True, frozen=True)
class ModuleHostContext:
    """Give one feature module only its configuration and private filesystem roots."""

    module_id: str
    workspace_root: Path
    data_dir: Path
    settings: dict[str, Any]
    source: str


@dataclass(slots=True, frozen=True)
class ModuleContextRequest:
    """Describe one inference context without exposing mutable AIIX services."""

    origin: InferenceOrigin
    target: InferenceTarget
    messages: tuple[CanonicalMessage, ...]
    session_config: dict[str, Any]


@runtime_checkable
class ContextProvider(Protocol):
    """Contribute prompt parts to one model inference.

    Parts are filed as the prompt node's `custom` content whatever section they
    were built with.
    """

    def contribute(self, request: ModuleContextRequest) -> Iterable[PromptPart]:
        """Return zero or more prompt parts."""


@dataclass(slots=True, frozen=True)
class ModuleRuntimeCreateContext:
    """Describe a module-runtime wrapper that AIIX has admitted for creation."""

    module_id: str
    runtime_kind: str
    runtime_id: str
    session_id: str | None
    source_runtime_id: str
    workspace_root: Path
    data_dir: Path
    settings: dict[str, Any]


ToolHandler = Callable[[dict[str, object], ToolExecutionContext], ToolResult]
RuntimeFactory = Callable[[ModuleRuntimeCreateContext], RuntimeModule]
RuntimeCreatedHandler = Callable[[RuntimeObject], None]
RuntimeResultHandler = Callable[[RuntimeObject, RuntimeInstruction, Any], None]
RuntimeErrorHandler = Callable[[RuntimeObject, RuntimeInstruction, BaseException], None]
TaskFlowListener = Callable[["ModuleTaskFlowSnapshot"], None]
TaskFlowUnsubscribe = Callable[[], None]


@dataclass(slots=True, frozen=True)
class ModuleTaskFlowNode:
    """One display-safe sequential task supplied by a feature module."""

    node_id: str
    name: str
    status: str


@dataclass(slots=True, frozen=True)
class ModuleTaskFlowSnapshot:
    """A complete task-flow snapshot suitable for frontend projection."""

    session_id: str
    flow_id: str
    name: str
    status: str
    revision: int
    nodes: tuple[ModuleTaskFlowNode, ...]


@runtime_checkable
class TaskFlowSource(Protocol):
    """Publish complete task-flow snapshots whenever module state changes."""

    def subscribe_task_flow(self, listener: TaskFlowListener) -> TaskFlowUnsubscribe:
        """Subscribe a listener and return an idempotent removal callback."""


@dataclass(slots=True, frozen=True)
class ToolContribution:
    definition: ToolDefinition
    handler: ToolHandler
    audiences: frozenset[ToolAudience]


@dataclass(slots=True, frozen=True)
class ContextContribution:
    module_id: str
    provider: ContextProvider | Callable[[ModuleContextRequest], Iterable[PromptPart]]
    priority: int


@dataclass(slots=True, frozen=True)
class RuntimeContribution:
    module_id: str
    local_kind: str
    runtime_kind: str
    factory: RuntimeFactory
    persistent: bool
    max_operations: int
    on_created: RuntimeCreatedHandler | None = None
    on_result: RuntimeResultHandler | None = None
    on_error: RuntimeErrorHandler | None = None


@dataclass(slots=True, frozen=True)
class TaskFlowContribution:
    module_id: str
    source: TaskFlowSource


@dataclass(slots=True)
class ModuleContributions:
    tools: list[ToolContribution] = field(default_factory=list)
    contexts: list[ContextContribution] = field(default_factory=list)
    runtimes: list[RuntimeContribution] = field(default_factory=list)
    task_flows: list[TaskFlowContribution] = field(default_factory=list)
    units: list[Any] = field(default_factory=list)


class ModuleRegistrar:
    """Collect declared capabilities while keeping core services inaccessible."""

    def __init__(self, module_id: str) -> None:
        self.module_id = module_id
        self.contributions = ModuleContributions()
        self._runtime_kinds: set[str] = set()

    def add_tool(
        self,
        definition: ToolDefinition,
        handler: ToolHandler,
        *,
        audiences: Iterable[ToolAudience] = (ToolAudience.MAIN_AGENT,),
    ) -> None:
        """Register one namespaced tool for selected existing agent surfaces."""

        required_prefix = f"{self.module_id}_"
        if not definition.name.startswith(required_prefix):
            raise ValueError(
                f"Module tool '{definition.name}' must start with '{required_prefix}'."
            )
        resolved = frozenset(audiences)
        if not resolved:
            raise ValueError("A module tool must have at least one audience.")
        if not all(isinstance(audience, ToolAudience) for audience in resolved):
            raise TypeError("Module tool audiences must be ToolAudience members.")
        self.contributions.tools.append(
            ToolContribution(definition, handler, resolved)
        )

    def add_context_provider(
        self,
        provider: ContextProvider | Callable[[ModuleContextRequest], Iterable[PromptPart]],
        *,
        priority: int = 100,
    ) -> None:
        """Register one deterministic canonical-context contributor."""

        if not callable(provider) and not isinstance(provider, ContextProvider):
            raise TypeError("A context provider must be callable or implement contribute().")
        self.contributions.contexts.append(
            ContextContribution(self.module_id, provider, int(priority))
        )

    def add_runtime(
        self,
        local_kind: str,
        factory: RuntimeFactory,
        *,
        persistent: bool = False,
        max_operations: int = 1,
        on_created: RuntimeCreatedHandler | None = None,
        on_result: RuntimeResultHandler | None = None,
        on_error: RuntimeErrorHandler | None = None,
    ) -> str:
        """Register an orchestrator-created runtime kind and return its full name."""

        normalized = _normalize_component(local_kind, "runtime kind")
        if normalized in self._runtime_kinds:
            raise ValueError(f"Duplicate module runtime kind: {normalized}")
        if max_operations < 1:
            raise ValueError("Module runtime max_operations must be at least 1.")
        full_kind = f"module.{self.module_id}.{normalized}"
        self._runtime_kinds.add(normalized)
        self.contributions.runtimes.append(
            RuntimeContribution(
                module_id=self.module_id,
                local_kind=normalized,
                runtime_kind=full_kind,
                factory=factory,
                persistent=bool(persistent),
                max_operations=int(max_operations),
                on_created=on_created,
                on_result=on_result,
                on_error=on_error,
            )
        )
        return full_kind

    def add_unit(self, unit: Any) -> None:
        """Add a module-owned lifecycle/health unit."""

        if unit in self.contributions.units:
            raise ValueError("The same module unit cannot be registered twice.")
        self.contributions.units.append(unit)

    def add_task_flow_source(self, source: TaskFlowSource) -> None:
        """Register a source of complete, display-safe sequential task snapshots."""

        if not isinstance(source, TaskFlowSource):
            raise TypeError(
                "A task-flow source must implement subscribe_task_flow(listener)."
            )
        self.contributions.task_flows.append(
            TaskFlowContribution(self.module_id, source)
        )


@runtime_checkable
class FeatureModule(Protocol):
    """Minimal protocol implemented by official and external feature modules."""

    def register(self, registrar: ModuleRegistrar) -> None:
        """Declare contributions before AIIX freezes its composition."""


def _normalize_component(value: str, label: str) -> str:
    normalized = str(value).strip().lower()
    if not normalized or not normalized[0].isalpha() or not all(
        character.isalnum() or character == "_" for character in normalized
    ):
        raise ValueError(
            f"Module {label} must start with a letter and contain only "
            "lowercase letters, numbers, and '_'."
        )
    return normalized
