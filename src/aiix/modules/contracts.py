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
    ToolRegistry,
)


class ToolAudience(str, Enum):
    """Select which existing AIIX surfaces receive a contributed tool."""

    MAIN_AGENT = "main_agent"
    SUBAGENT = "subagent"
    DIRECT = "direct"


def _shell_job_activity_unknown(signature: str) -> bool | None:
    return None


@dataclass(slots=True, frozen=True)
class ModuleHostContext:
    """Give one feature module only its configuration and private filesystem roots."""

    module_id: str
    workspace_root: Path
    data_dir: Path
    settings: dict[str, Any]
    source: str
    # Read-only: whether the shell job with this signature is still queued or
    # running (True), ended or unknown to the workspace (False), or cannot be
    # told yet because the shell job manager is not bound (None).
    shell_job_active: Callable[[str], "bool | None"] = _shell_job_activity_unknown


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


@dataclass(slots=True, frozen=True)
class AreaAgentContext:
    """Identify one agent of a module-contributed working area.

    Handed to the area's workspace provider before the agent exists and to its end
    hook after its runtime ended. It names the agent; it is not a handle to it.
    """

    module_id: str
    area: str
    session_id: str
    runtime_id: str
    parent_runtime_id: str
    session_workspace: str
    data_dir: Path
    # The job signatures a yielded agent handed to its parent, so an end hook can
    # keep anything those still-running jobs need.
    handoff_job_signatures: tuple[str, ...] = ()


@dataclass(slots=True, frozen=True)
class ToolConfirmationRequest:
    """Describe one pending tool call to a module's conditional confirmation hook."""

    tool_name: str
    arguments: dict[str, object]
    session_id: str | None
    session_workspace: str | None


@dataclass(slots=True, frozen=True)
class ShellGuardContext:
    """Describe one shell command an agent of a module area is about to run."""

    session_id: str
    runtime_id: str
    area: str
    command: str
    working_directory: Path
    workspace: str
    session_workspace: str


ToolHandler = Callable[[dict[str, object], ToolExecutionContext], ToolResult]
# Return None (or False) to run the call directly, True to ask with a generic
# reason, or a string to ask with that reason shown to the user.
ToolConfirmationHook = Callable[[ToolConfirmationRequest], "bool | str | None"]
AreaWorkspaceProvider = Callable[[AreaAgentContext], "Path | str"]
AreaEndHook = Callable[[AreaAgentContext, str], None]
# Return a refusal reason, or None to let the command run.
ShellGuard = Callable[[ShellGuardContext], "str | None"]
MODULE_AREA_AUDIENCES = frozenset({"main", "subagent"})
# Core groups a module area may opt into. `internet` is never grantable: the
# quarantined research area is the only holder of web tools.
MODULE_AREA_CORE_GROUPS = frozenset({"local", "memory"})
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
    confirmation: ToolConfirmationHook | None = None


@dataclass(slots=True, frozen=True)
class AreaContribution:
    """One agent working area declared by a module."""

    module_id: str
    name: str
    description: str
    prompt: str
    audiences: frozenset[str]
    tool_groups: frozenset[str]
    max_iterations: int
    summary_budget: int
    workspace: AreaWorkspaceProvider | None = None
    on_end: AreaEndHook | None = None
    allow_memory_context: bool = False
    exclude_tools: frozenset[str] = frozenset()
    allow_memory_reports: bool = False

    @property
    def prompt_name(self) -> str:
        return module_area_prompt_name(self.module_id, self.name)


@dataclass(slots=True, frozen=True)
class ShellGuardContribution:
    module_id: str
    area: str
    guard: ShellGuard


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
class MemoryHooks:
    """Optional operations supplied by the one selected memory module."""

    context: Callable[[ModuleContextRequest, Any], Iterable[PromptPart]] | None = None
    input_applied: Callable[[str, str, str, tuple[str, ...], dict[str, Any]], str | dict[str, Any] | None] | None = None
    project_note: Callable[[str | dict[str, Any], set[str]], str | None] | None = None
    session_open: Callable[[str], None] | None = None
    session_close: Callable[[str], None] | None = None
    shutdown: Callable[[], None] | None = None
    topic_fold: Callable[[Any], None] | None = None
    topic_focus: Callable[[str, Any], None] | None = None
    child_start: Callable[[str, str, str, str, Callable[[], bool], bool, bool], None] | None = None
    child_report: Callable[[str, str, str, tuple[str, ...]], None] | None = None
    child_end: Callable[[str], None] | None = None
    section: str = ""
    tools: ToolRegistry | None = None
    transcript_target: Callable[[str, dict[str, Any]], str | None] | None = None
    fold_prompt: str = ""
    fold_schema: dict[str, Any] = field(default_factory=dict)
    parse_fold: Callable[[dict[str, Any]], dict[str, Any]] | None = None
    guide: str = ""
    session_end: Callable[[Any], None] | None = None


@dataclass(frozen=True, slots=True)
class MemoryHost:
    """Host operations available at activation, after selection succeeds."""

    path: Path | None
    complete: Callable[..., Any]
    config: Callable[..., dict[str, Any]]
    transcript: Callable[[str], Any]
    metadata: Callable[..., Any]
    thread: Callable[..., list[Any]]
    is_topic: Callable[[str], bool]
    read_attachment: Callable[[str, str, str], Any]
    attach: Callable[..., None]
    summarize: Callable[..., Any]


@dataclass(frozen=True, slots=True)
class MemoryContribution:
    module_id: str
    activate: Callable[[MemoryHost], MemoryHooks]
    viewer: Callable[[Path, Path | None], dict[str, Any]] | None
    accepts_path: bool

    @property
    def runtime_kind(self) -> str:
        return f"module.{self.module_id}.memory"


@dataclass(slots=True)
class ModuleContributions:
    memory: MemoryContribution | None = None
    tools: list[ToolContribution] = field(default_factory=list)
    contexts: list[ContextContribution] = field(default_factory=list)
    runtimes: list[RuntimeContribution] = field(default_factory=list)
    task_flows: list[TaskFlowContribution] = field(default_factory=list)
    units: list[Any] = field(default_factory=list)
    areas: list[AreaContribution] = field(default_factory=list)
    shell_guards: list[ShellGuardContribution] = field(default_factory=list)


class ModuleRegistrar:
    """Collect declared capabilities while keeping core services inaccessible."""

    def __init__(self, module_id: str) -> None:
        self.module_id = module_id
        self.contributions = ModuleContributions()
        self._runtime_kinds: set[str] = set()

    def add_memory_module(
        self,
        activate: Callable[[MemoryHost], MemoryHooks],
        *,
        version: int = 1,
        viewer: Callable[[Path, Path | None], dict[str, Any]] | None = None,
        accepts_path: bool = False,
    ) -> None:
        """Declare a memory capability. Activation is deferred until selection."""
        if type(version) is not int or version != 1 or not callable(activate):
            raise ValueError("Unsupported memory module contract.")
        if viewer is not None and not callable(viewer):
            raise ValueError("A memory viewer must be callable.")
        if type(accepts_path) is not bool:
            raise ValueError("accepts_path must be a boolean.")
        if self.contributions.memory is not None:
            raise ValueError("Duplicate memory capability.")
        self.contributions.memory = MemoryContribution(
            self.module_id, activate, viewer, accepts_path
        )

    def add_tool(
        self,
        definition: ToolDefinition,
        handler: ToolHandler,
        *,
        audiences: Iterable[ToolAudience] = (ToolAudience.MAIN_AGENT,),
        confirmation: ToolConfirmationHook | None = None,
    ) -> None:
        """Register one namespaced tool for selected existing agent surfaces.

        `definition.tool_group` is `local` or one of this module's own groups
        (`module.<module_id>` or `module.<module_id>.<name>`); only areas that opt
        into a module group see its tools. `confirmation` decides per call whether
        the user is asked first; `definition.requires_confirmation` always asks.
        """

        required_prefix = f"{self.module_id}_"
        if not definition.name.startswith(required_prefix):
            raise ValueError(
                f"Module tool '{definition.name}' must start with '{required_prefix}'."
            )
        if not self._owns_tool_group(definition.tool_group):
            raise ValueError(
                f"Module tool '{definition.name}' has tool group "
                f"'{definition.tool_group}'; use 'local' or "
                f"'module.{self.module_id}[.<name>]'."
            )
        if definition.runtime_kind != "shell_execution":
            raise ValueError(
                f"Module tool '{definition.name}' must execute in the shared "
                "shell execution runtime."
            )
        resolved = frozenset(audiences)
        if not resolved:
            raise ValueError("A module tool must have at least one audience.")
        if not all(isinstance(audience, ToolAudience) for audience in resolved):
            raise TypeError("Module tool audiences must be ToolAudience members.")
        if confirmation is not None and not callable(confirmation):
            raise TypeError("A tool confirmation hook must be callable.")
        self.contributions.tools.append(
            ToolContribution(definition, handler, resolved, confirmation)
        )

    def add_agent_area(
        self,
        name: str,
        *,
        description: str,
        prompt: str,
        audiences: Iterable[str] = ("subagent",),
        tool_groups: Iterable[str],
        max_iterations: int = 12,
        summary_budget: int = 2000,
        workspace: AreaWorkspaceProvider | None = None,
        on_end: AreaEndHook | None = None,
        allow_memory_context: bool = False,
        exclude_tools: Iterable[str] = (),
        allow_memory_reports: bool = False,
    ) -> str:
        """Declare one agent working area and return its name.

        The name is the module ID or starts with `<module_id>_`. `prompt` is the
        area prompt's text. `workspace`, for subagent areas, returns the agent's
        own workspace inside this module's data directory instead of the session
        workspace; `on_end` runs once its runtime ended.
        """

        normalized = _normalize_component(name, "area name")
        if normalized != self.module_id and not normalized.startswith(
            f"{self.module_id}_"
        ):
            raise ValueError(
                f"Module area '{normalized}' must be '{self.module_id}' or start "
                f"with '{self.module_id}_'."
            )
        if any(area.name == normalized for area in self.contributions.areas):
            raise ValueError(f"Duplicate module area: {normalized}")
        description = str(description).strip()
        prompt = str(prompt).strip()
        if not description:
            raise ValueError(f"Module area '{normalized}' must have a description.")
        if not prompt:
            raise ValueError(f"Module area '{normalized}' must have a prompt.")
        resolved_audiences = frozenset(str(value).strip() for value in audiences)
        if len(resolved_audiences) != 1 or not resolved_audiences <= MODULE_AREA_AUDIENCES:
            raise ValueError(
                f"Module area '{normalized}' audiences must be drawn from "
                "'main' and 'subagent'."
            )
        groups = frozenset(str(value).strip() for value in tool_groups)
        if not groups:
            raise ValueError(f"Module area '{normalized}' needs at least one tool group.")
        for group in groups:
            if group in MODULE_AREA_CORE_GROUPS or self._owns_tool_group(group):
                continue
            raise ValueError(
                f"Module area '{normalized}' cannot use tool group '{group}'."
            )
        if "memory" in groups and resolved_audiences != frozenset({"main"}):
            raise ValueError(
                f"Module area '{normalized}' may use the memory group only as a "
                "main-only area."
            )
        if (workspace is not None or on_end is not None) and (
            resolved_audiences != frozenset({"subagent"})
        ):
            raise ValueError(
                f"Module area '{normalized}' may set a workspace or end hook only "
                "as a subagent-only area."
            )
        for hook in (workspace, on_end):
            if hook is not None and not callable(hook):
                raise TypeError("Module area hooks must be callable.")
        if int(max_iterations) < 1 or int(summary_budget) < 1:
            raise ValueError(
                f"Module area '{normalized}' max_iterations and summary_budget "
                "must be at least 1."
            )
        self.contributions.areas.append(
            AreaContribution(
                module_id=self.module_id,
                name=normalized,
                description=description,
                prompt=prompt,
                audiences=resolved_audiences,
                tool_groups=groups,
                max_iterations=int(max_iterations),
                summary_budget=int(summary_budget),
                workspace=workspace,
                on_end=on_end,
                allow_memory_context=allow_memory_context,
                exclude_tools=frozenset(exclude_tools),
                allow_memory_reports=allow_memory_reports,
            )
        )
        return normalized

    def add_shell_guard(self, area: str, guard: ShellGuard) -> None:
        """Vet every `shell_command` an agent of one of this module's areas runs.

        Register the area first. The guard returns a refusal reason, or None.
        """

        normalized = _normalize_component(area, "area name")
        if not any(item.name == normalized for item in self.contributions.areas):
            raise ValueError(
                f"Shell guard area '{normalized}' is not an area of module "
                f"'{self.module_id}'."
            )
        if not callable(guard):
            raise TypeError("A shell guard must be callable.")
        self.contributions.shell_guards.append(
            ShellGuardContribution(self.module_id, normalized, guard)
        )

    def _owns_tool_group(self, group: str) -> bool:
        own = f"module.{self.module_id}"
        if group == "local" or group == own:
            return True
        if not group.startswith(own + "."):
            return False
        suffix = group[len(own) + 1 :]
        try:
            return _normalize_component(suffix, "tool group") == suffix
        except ValueError:
            return False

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


def module_area_prompt_name(module_id: str, area: str) -> str:
    """Return the prompt-collection name of a module area's prompt."""

    return f"module:{module_id}/areas/{area}"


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
