"""Discover, compose, and supervise optional AIIX feature modules."""

from __future__ import annotations

import importlib
import importlib.metadata
import importlib.util
import json
import os
import re
import sys
import types
from dataclasses import dataclass, replace
from enum import Enum
from pathlib import Path
from typing import Any, Callable

from packaging.specifiers import InvalidSpecifier, SpecifierSet

from aiix.domain.context_graph import PromptPart
from aiix.domain.protocol import new_message_id
from aiix.modules.contracts import (
    AreaAgentContext,
    AreaContribution,
    ContextContribution,
    ShellGuardContext,
    ToolConfirmationRequest,
    ToolContribution,
    FeatureModule,
    ModuleContextRequest,
    ModuleContributions,
    ModuleHostContext,
    ModuleRegistrar,
    ModuleRuntimeCreateContext,
    ModuleTaskFlowSnapshot,
    RuntimeContribution,
    ToolAudience,
)
from aiix.orchestration.event_contract import (
    Source,
    TaskFlowNode,
    TaskFlowUpdated,
    build_workflow_package,
)
from aiix.orchestration.ports import InterfaceEndpoint, PortPackage, read_package
from aiix.runtime.runtime_object import (
    RuntimeInstruction,
    RuntimeOperationKey,
    RuntimeObject,
)
from aiix.runtime.runtime_registry import RuntimeRegistry
from aiix.modules.contracts import MemoryContribution, MemoryHooks
from aiix.runtime.tool_registry import ToolRegistry
from aiix.unit import AiixUnit

MODULE_API_VERSION = "1"
MODULE_ID_PATTERN = re.compile(r"^[a-z][a-z0-9_]*$")
MODULE_KIND_PATTERN = re.compile(r"^module\.[a-z][a-z0-9_]*\.[a-z][a-z0-9_]*$")
INSTALL_RECORD = "install-record.json"
EXTERNAL_MODULES_DIRNAME = "modules"
MODULE_DATA_DIRNAME = "module_data"


class ModuleError(RuntimeError):
    """Report an invalid, incompatible, or failed feature module."""


@dataclass(slots=True, frozen=True)
class ModuleDescriptor:
    """Non-executable discovery metadata for one available module."""

    module_id: str
    source: str
    root: Path
    entrypoint: str
    version: str
    module_api: str
    requires_aiix: str = ""

    def to_dict(self, *, enabled: bool = False) -> dict[str, object]:
        return {
            "id": self.module_id,
            "source": self.source,
            "root": str(self.root),
            "entrypoint": self.entrypoint,
            "version": self.version,
            "module_api": self.module_api,
            "requires_aiix": self.requires_aiix,
            "enabled": enabled,
        }


@dataclass(slots=True)
class _LoadedModule:
    descriptor: ModuleDescriptor
    instance: FeatureModule
    settings: dict[str, Any]
    contributions: ModuleContributions


class ModuleManager(AiixUnit):
    """Own module discovery, activation, contributions, health, and custom runtimes."""

    def __init__(
        self,
        *,
        workspace_root: Path,
        config: dict[str, Any] | None,
        runtime_registry: RuntimeRegistry,
        official_root: Path | None = None,
        external_root: Path | None = None,
        data_root: Path | None = None,
        event_publisher: Callable[[object], None] | None = None,
    ) -> None:
        super().__init__()
        self.workspace_root = workspace_root.resolve()
        self.official_root = (
            official_root.resolve()
            if official_root is not None
            else _default_official_root()
        )
        self.external_root = (
            external_root.resolve()
            if external_root is not None
            else self.workspace_root / EXTERNAL_MODULES_DIRNAME
        )
        self.data_root = (
            data_root.resolve()
            if data_root is not None
            else self.workspace_root / MODULE_DATA_DIRNAME
        )
        self._runtime_registry = runtime_registry
        self._event_publisher = event_publisher
        self._configured = _normalize_module_config(config)
        self._available: dict[str, ModuleDescriptor] = {}
        self._loaded: dict[str, _LoadedModule] = {}
        self._runtime_contributions: dict[str, RuntimeContribution] = {}
        self._area_contributions: dict[str, AreaContribution] = {}
        self._tool_contributions: dict[str, tuple[str, ToolContribution]] = {}
        self.memory: MemoryContribution | None = None
        self.memory_hooks = MemoryHooks()
        self.memory_access = None
        self.session_ending = None
        self.apply_memory_input = None
        self._current_session = None
        self._memory_children: dict[str, bool] = {}
        self._errors: dict[str, str] = {}
        self._shell_job_status: Callable[[str], str | None] | None = None
        self._started_units: list[Any] = []
        self._task_flow_unsubscribers: list[Callable[[], None]] = []

    @property
    def enabled_ids(self) -> tuple[str, ...]:
        return tuple(sorted(self._loaded))

    @property
    def runtime_kinds(self) -> tuple[str, ...]:
        return tuple(sorted(self._runtime_contributions))

    def memory_event(self, name: str, *args: Any, default: Any = None) -> Any:
        """Optional hooks degrade to empty context without failing a turn."""
        if self.memory is None:
            return default
        if name in {"session_open", "session_close", "shutdown"}:
            prior = self._current_session
            if name == "session_open":
                self._current_session = args[0]
            elif name == "shutdown" or prior == args[0]:
                self._current_session = None
            if prior and prior != self._current_session and self.session_ending:
                try:
                    self.session_ending(prior)
                except Exception as exc:
                    self._errors[self.memory.module_id] = f"session end failed ({type(exc).__name__})"
        if name == "child_start":
            self._memory_children[args[1]] = args[5]
        elif name == "child_end":
            if args[0] not in self._memory_children:
                return default
            del self._memory_children[args[0]]
        elif name == "context":
            origin = args[0].origin
            if origin.parent_runtime_id and origin.runtime_id not in self._memory_children:
                return default
        handler = self.apply_memory_input if name == "input_applied" else getattr(self.memory_hooks, name)
        if handler is None:
            return default
        try:
            result = handler(*args)
            if name == "context":
                allowed = self._memory_children.get(origin.runtime_id, True)
                return tuple(p for p in result if isinstance(p, PromptPart)
                             and (allowed or p.kind == "behavior_guide"))
            return result
        except Exception as exc:
            if self.memory:
                self._errors[self.memory.module_id] = f"{name} failed ({type(exc).__name__})"
            return default

    def bind_shell_job_status(self, reader: Callable[[str], str | None]) -> None:
        """Bind the reader of a shell job's durable status (None: no such job)."""

        self._shell_job_status = reader

    def shell_job_active(self, signature: str) -> bool | None:
        """Tell a module whether one shell job is still queued or running.

        None means it cannot be told: no reader is bound yet, or reading failed.
        """

        from aiix.runtime.shell_job_store import SHELL_JOB_TERMINAL_STATUSES

        reader = self._shell_job_status
        if reader is None:
            return None
        try:
            status = reader(signature)
        except Exception:  # noqa: BLE001
            return None
        if status is None:
            return False
        return status not in SHELL_JOB_TERMINAL_STATUSES

    def discover(self) -> dict[str, ModuleDescriptor]:
        """Scan trusted official conventions and installed external records."""

        available: dict[str, ModuleDescriptor] = {}
        for descriptor in _discover_official(self.official_root):
            available[descriptor.module_id] = descriptor
        required_external_ids = {
            module_id
            for module_id, item in self._configured.items()
            if item["enabled"] and module_id not in available
        }
        for descriptor in _discover_external(
            self.external_root,
            required_ids=required_external_ids,
        ):
            if descriptor.module_id in available:
                # Official IDs always win. The installer refuses this collision; an
                # old/manual conflicting folder must not make the trusted official
                # module unavailable at startup.
                continue
            available[descriptor.module_id] = descriptor
        self._available = available
        return dict(available)

    def load_enabled(self, *, inspect_only: bool = False) -> None:
        """Import and register only modules explicitly enabled by workspace config."""

        if _modules_disabled_by_environment():
            return
        self.discover()
        for module_id in sorted(self._configured):
            item = self._configured[module_id]
            if not item["enabled"]:
                continue
            descriptor = self._available.get(module_id)
            if descriptor is None:
                raise ModuleError(
                    f"Enabled module '{module_id}' is not installed or official."
                )
            self._validate_compatibility(descriptor)
            host = ModuleHostContext(
                module_id=module_id,
                workspace_root=self.workspace_root,
                data_dir=self.data_root / module_id,
                settings=dict(item["settings"]),
                source=descriptor.source,
                shell_job_active=self.shell_job_active,
            )
            if not inspect_only:
                host.data_dir.mkdir(parents=True, exist_ok=True)
            factory = _load_symbol(descriptor)
            try:
                instance = factory(host)
            except Exception as exc:  # noqa: BLE001
                raise ModuleError(f"Module '{module_id}' could not be created: {exc}") from exc
            if not isinstance(instance, FeatureModule):
                raise ModuleError(
                    f"Module '{module_id}' entry point must return an object with register()."
                )
            registrar = ModuleRegistrar(module_id)
            try:
                instance.register(registrar)
            except Exception as exc:  # noqa: BLE001
                raise ModuleError(f"Module '{module_id}' registration failed: {exc}") from exc
            loaded = _LoadedModule(
                descriptor=descriptor,
                instance=instance,
                settings=dict(item["settings"]),
                contributions=registrar.contributions,
            )
            memory = registrar.contributions.memory
            if memory is not None:
                if self.memory is not None:
                    raise ModuleError(
                        f"Conflicting memory modules: {self.memory.module_id}, {module_id}. "
                        "Enable only one in core.modules."
                    )
                if any(r.runtime_kind == memory.runtime_kind for r in registrar.contributions.runtimes):
                    raise ModuleError(f"Reserved memory runtime kind: {memory.runtime_kind}")
                self.memory = memory
            self._loaded[module_id] = loaded
            for runtime in registrar.contributions.runtimes:
                if runtime.runtime_kind in self._runtime_contributions:
                    raise ModuleError(
                        f"Duplicate module runtime kind: {runtime.runtime_kind}"
                    )
                self._runtime_contributions[runtime.runtime_kind] = runtime
            for area in registrar.contributions.areas:
                if area.name in self._area_contributions:
                    raise ModuleError(f"Duplicate module area: {area.name}")
                self._area_contributions[area.name] = area

    def agent_areas(self) -> tuple[AreaContribution, ...]:
        """Return every enabled module's agent areas in stable module order."""

        return tuple(
            area
            for module_id in sorted(self._loaded)
            for area in self._loaded[module_id].contributions.areas
        )

    def area_workspace(
        self,
        area_name: str,
        *,
        session_id: str,
        runtime_id: str,
        parent_runtime_id: str,
        session_workspace: str,
    ) -> str | None:
        """Ask a module area for one new agent's workspace, or None for the session's.

        The path must lie inside the module's own data directory; the directory is
        created. A provider failure fails the agent's creation rather than letting it
        run somewhere its module did not choose.
        """

        area = self._area_contributions.get(area_name)
        if area is None or area.workspace is None:
            return None
        data_dir = (self.data_root / area.module_id).resolve()
        context = AreaAgentContext(
            module_id=area.module_id,
            area=area.name,
            session_id=session_id,
            runtime_id=runtime_id,
            parent_runtime_id=parent_runtime_id,
            session_workspace=session_workspace,
            data_dir=data_dir,
        )
        try:
            raw = area.workspace(context)
        except Exception as exc:  # noqa: BLE001
            self._errors[area.module_id] = str(exc)
            raise ModuleError(
                f"Module area '{area.name}' workspace provider failed: {exc}"
            ) from exc
        path = Path(raw).expanduser().resolve()
        if path == data_dir or data_dir not in path.parents:
            raise ModuleError(
                f"Module area '{area.name}' workspace must be inside {data_dir}."
            )
        path.mkdir(parents=True, exist_ok=True)
        return str(path)

    def area_agent_ended(
        self,
        area_name: str,
        end_state: str,
        *,
        session_id: str,
        runtime_id: str,
        parent_runtime_id: str,
        session_workspace: str,
        handoff_job_signatures: tuple[str, ...] = (),
    ) -> None:
        """Tell a module area that one of its agents' runtimes ended.

        Best-effort: a failing hook is recorded as module health, never raised into
        the subagent's completion path.
        """

        area = self._area_contributions.get(area_name)
        if area is None or area.on_end is None:
            return
        context = AreaAgentContext(
            module_id=area.module_id,
            area=area.name,
            session_id=session_id,
            runtime_id=runtime_id,
            parent_runtime_id=parent_runtime_id,
            session_workspace=session_workspace,
            data_dir=(self.data_root / area.module_id).resolve(),
            handoff_job_signatures=tuple(handoff_job_signatures),
        )
        try:
            area.on_end(context, end_state)
        except Exception as exc:  # noqa: BLE001
            self._errors[area.module_id] = f"Area end hook failed: {exc}"

    def check_shell_command(self, context: ShellGuardContext) -> str | None:
        """Run the shell guards of the caller's area; return the first refusal."""

        for module_id in sorted(self._loaded):
            for item in self._loaded[module_id].contributions.shell_guards:
                if item.area != context.area:
                    continue
                try:
                    refusal = item.guard(context)
                except Exception as exc:  # noqa: BLE001
                    # A guard that cannot decide refuses: it exists to stop commands.
                    self._errors[module_id] = f"Shell guard failed: {exc}"
                    return f"The {module_id} shell guard failed: {exc}"
                if refusal:
                    return str(refusal)
        return None

    def confirmation_for(self, request: ToolConfirmationRequest) -> str | None:
        """Return the reason to ask the user before a module tool call, or None.

        Only module tools are decided here; every other call returns None and is
        left to the core policy.
        """

        entry = self._tool_contributions.get(request.tool_name)
        if entry is None:
            return None
        module_id, contribution = entry
        if contribution.definition.requires_confirmation:
            return f"{request.tool_name} requires confirmation"
        if contribution.confirmation is None:
            return None
        try:
            decision = contribution.confirmation(request)
        except Exception as exc:  # noqa: BLE001
            # Asking is the safe failure of a hook that decides whether to ask.
            self._errors[module_id] = f"Confirmation hook failed: {exc}"
            return f"{request.tool_name} confirmation check failed; please review"
        if decision is None or decision is False:
            return None
        if decision is True:
            return f"{request.tool_name} requires confirmation"
        return str(decision)

    def install_tool_contributions(
        self,
        *,
        main: ToolRegistry,
        subagent: ToolRegistry,
        execution: ToolRegistry,
    ) -> None:
        """Project declared tools into existing registries without bypassing execution."""

        for module_id in sorted(self._loaded):
            for contribution in self._loaded[module_id].contributions.tools:
                self._tool_contributions[contribution.definition.name] = (
                    module_id,
                    contribution,
                )
                direct = ToolAudience.DIRECT in contribution.audiences
                definition = replace(contribution.definition, direct_callable=direct)
                execution.register(definition, contribution.handler)
                if ToolAudience.MAIN_AGENT in contribution.audiences:
                    main.register(definition, contribution.handler)
                if ToolAudience.SUBAGENT in contribution.audiences:
                    subagent.register(definition, contribution.handler)

    def context_contributions(self) -> tuple[ContextContribution, ...]:
        """Return providers in stable priority/module/registration order."""

        contributions: list[tuple[int, str, int, ContextContribution]] = []
        for module_id in sorted(self._loaded):
            for index, contribution in enumerate(
                self._loaded[module_id].contributions.contexts
            ):
                contributions.append(
                    (contribution.priority, module_id, index, contribution)
                )
        return tuple(item[3] for item in sorted(contributions, key=lambda item: item[:3]))

    def contribute_context(
        self,
        request: ModuleContextRequest,
    ) -> tuple[PromptPart, ...]:
        """Invoke enabled providers and validate their canonical output."""

        blocks: list[PromptPart] = []
        for contribution in self.context_contributions():
            provider = contribution.provider
            try:
                produced = (
                    provider.contribute(request)
                    if hasattr(provider, "contribute")
                    else provider(request)  # type: ignore[operator]
                )
                items = tuple(produced)
            except Exception as exc:  # noqa: BLE001
                self._errors[contribution.module_id] = str(exc)
                raise ModuleError(
                    f"Module '{contribution.module_id}' context contribution failed: {exc}"
                ) from exc
            if not all(isinstance(item, PromptPart) for item in items):
                self._errors[contribution.module_id] = (
                    "Context provider returned a non-PromptPart value."
                )
                raise ModuleError(
                    f"Module '{contribution.module_id}' context providers must return "
                    "PromptPart values."
                )
            blocks.extend(items)
        return tuple(blocks)

    def create_runtime(
        self,
        runtime_kind: str,
        session_id: str | None,
        source_runtime_id: str,
    ) -> RuntimeObject | None:
        """Create a registered module runtime through the orchestrator-owned registry."""

        contribution = self._runtime_contributions.get(runtime_kind)
        if contribution is None:
            return None
        loaded = self._loaded[contribution.module_id]
        runtime_id = new_message_id(
            f"runtime_{contribution.module_id}_{contribution.local_kind}"
        )
        create_context = ModuleRuntimeCreateContext(
            module_id=contribution.module_id,
            runtime_kind=runtime_kind,
            runtime_id=runtime_id,
            session_id=session_id,
            source_runtime_id=source_runtime_id,
            workspace_root=self.workspace_root,
            data_dir=self.data_root / contribution.module_id,
            settings=dict(loaded.settings),
        )
        try:
            runtime_module = contribution.factory(create_context)
        except Exception as exc:  # noqa: BLE001
            self._errors[contribution.module_id] = str(exc)
            raise
        enum_type = getattr(type(runtime_module), "PortDataType", None)
        if not (
            isinstance(enum_type, type)
            and issubclass(enum_type, Enum)
            and callable(getattr(runtime_module, "run", None))
        ):
            raise ModuleError(
                f"Runtime '{runtime_kind}' must implement run() and declare a "
                "nested PortDataType enum."
            )
        runtime = self._runtime_registry.create(
            runtime_kind=runtime_kind,
            session_id=session_id,
            runtime_id=runtime_id,
            parent_runtime_id=source_runtime_id,
            signature=new_message_id("sig_module_runtime"),
            module=runtime_module,
            persistent=contribution.persistent,
            max_operations=contribution.max_operations,
            admission_timeout=None,
        )
        runtime.set_inbox_pending_handler(
            lambda target_id: self._drain_runtime_inbox(contribution, target_id)
        )
        start = getattr(runtime_module, "start", None)
        if callable(start):
            start(runtime.conduit)
        if contribution.on_created is not None:
            contribution.on_created(runtime)
        return runtime

    def _drain_runtime_inbox(
        self,
        contribution: RuntimeContribution,
        runtime_id: str,
    ) -> None:
        runtime = self._runtime_registry.get(runtime_id)
        if runtime is None:
            return
        instructions = runtime.drain_instructions()
        for index, instruction in enumerate(instructions):
            self._bind_runtime_work(runtime, instruction)
            started = runtime.start_operation(
                RuntimeOperationKey(
                    source_runtime_id=instruction.source or "unknown",
                    signature=instruction.signature,
                ),
                instruction.payload,
                on_result=lambda result, current=instruction: self._runtime_result(
                    contribution, runtime, current, result
                ),
                on_error=lambda exc, current=instruction: self._runtime_error(
                    contribution, runtime, current, exc
                ),
                thread_name=f"aiix-{contribution.runtime_kind}-{instruction.signature}",
                session_id=runtime.record.session_id,
            )
            if started:
                continue
            for pending in instructions[index:]:
                try:
                    runtime.queue_instruction(pending, notify=False)
                except Exception:  # noqa: BLE001
                    pass
            return

    def _bind_runtime_work(
        self,
        runtime: RuntimeObject,
        instruction: RuntimeInstruction,
    ) -> None:
        """Bind session/reporting ownership from the first typed work package."""

        _data_type, data = read_package(instruction.payload)
        session_id = data.get("session_id")
        parent_runtime_id = data.get("parent_runtime_id")
        if isinstance(session_id, str) and session_id.strip():
            self._runtime_registry.reparent(
                runtime.runtime_id,
                (
                    parent_runtime_id
                    if isinstance(parent_runtime_id, str) and parent_runtime_id
                    else instruction.source
                ),
                session_id.strip(),
            )

    def _runtime_result(
        self,
        contribution: RuntimeContribution,
        runtime: RuntimeObject,
        instruction: RuntimeInstruction,
        result: Any,
    ) -> None:
        if contribution.on_result is not None:
            contribution.on_result(runtime, instruction, result)

    def _runtime_error(
        self,
        contribution: RuntimeContribution,
        runtime: RuntimeObject,
        instruction: RuntimeInstruction,
        error: BaseException,
    ) -> None:
        if contribution.on_error is not None:
            contribution.on_error(runtime, instruction, error)
            return
        self._errors[contribution.module_id] = str(error)

    def catalog(self) -> list[dict[str, object]]:
        """Return available module metadata without importing disabled code."""

        if not self._available:
            self.discover()
        return [
            self._available[module_id].to_dict(enabled=module_id in self._loaded)
            for module_id in sorted(self._available)
        ]

    def module_errors(self) -> dict[str, str]:
        """Return each loaded module's current error; a healthy module is absent.

        An error the manager recorded for the module wins. Otherwise the module object
        and its added units are asked, in order, through their optional `last_error()`.
        """

        errors: dict[str, str] = {}
        for module_id in sorted(self._loaded):
            loaded = self._loaded[module_id]
            error = self._errors.get(module_id)
            if not error:
                for unit in (loaded.instance, *loaded.contributions.units):
                    error = _last_error_of(unit)
                    if error:
                        break
            if error:
                errors[module_id] = error
        return errors

    def loaded_module_ids(self) -> tuple[str, ...]:
        """Return the ids of enabled, loaded modules."""

        return tuple(sorted(self._loaded))

    def _validate_compatibility(self, descriptor: ModuleDescriptor) -> None:
        if descriptor.module_api != MODULE_API_VERSION:
            raise ModuleError(
                f"Module '{descriptor.module_id}' requires module API "
                f"{descriptor.module_api}; AIIX provides {MODULE_API_VERSION}."
            )
        if not descriptor.requires_aiix:
            return
        try:
            requirement = SpecifierSet(descriptor.requires_aiix)
        except InvalidSpecifier as exc:
            raise ModuleError(
                f"Module '{descriptor.module_id}' has an invalid AIIX version range."
            ) from exc
        version = _aiix_version()
        if version not in requirement:
            raise ModuleError(
                f"Module '{descriptor.module_id}' requires AIIX "
                f"{descriptor.requires_aiix}; installed version is {version}."
            )

    def _on_start(self) -> None:
        self._started_units = []
        self._task_flow_unsubscribers = []
        try:
            for module_id in sorted(self._loaded):
                loaded = self._loaded[module_id]
                if self._event_publisher is not None:
                    for contribution in loaded.contributions.task_flows:
                        remove = contribution.source.subscribe_task_flow(
                            lambda snapshot, source_id=module_id: self._publish_task_flow(
                                source_id, snapshot
                            )
                        )
                        if not callable(remove):
                            raise ModuleError(
                                f"Module '{module_id}' task-flow source did not return "
                                "an unsubscribe callback."
                            )
                        self._task_flow_unsubscribers.append(remove)
                for unit in (loaded.instance, *loaded.contributions.units):
                    if unit in self._started_units:
                        continue
                    start = getattr(unit, "start", None)
                    if callable(start):
                        start()
                        self._started_units.append(unit)
        except BaseException:
            for remove in reversed(self._task_flow_unsubscribers):
                try:
                    remove()
                except Exception:  # noqa: BLE001
                    pass
            self._task_flow_unsubscribers = []
            for unit in reversed(self._started_units):
                stop = getattr(unit, "stop", None)
                if callable(stop):
                    try:
                        stop()
                    except Exception:  # noqa: BLE001
                        pass
            self._started_units = []
            raise

    def _on_stop(self) -> None:
        for remove in reversed(self._task_flow_unsubscribers):
            try:
                remove()
            except Exception:  # noqa: BLE001
                pass
        self._task_flow_unsubscribers = []
        for unit in reversed(self._started_units):
            stop = getattr(unit, "stop", None)
            if callable(stop):
                stop()
        self._started_units = []

    def _publish_task_flow(
        self, module_id: str, snapshot: ModuleTaskFlowSnapshot
    ) -> None:
        """Validate and project one module snapshot through the orchestrator route."""

        if self._event_publisher is None:
            return
        if not isinstance(snapshot, ModuleTaskFlowSnapshot):
            self._errors[module_id] = "Task-flow source returned an invalid snapshot."
            return
        if not snapshot.session_id or not snapshot.flow_id or not snapshot.name:
            self._errors[module_id] = "Task-flow snapshot identifiers must not be empty."
            return
        try:
            nodes = tuple(
                TaskFlowNode(
                    node_id=node.node_id,
                    name=node.name,
                    status=node.status,
                )
                for node in snapshot.nodes
            )
            if not nodes or any(
                not node.node_id or not node.name or not node.status for node in nodes
            ):
                raise ValueError("Task-flow nodes must have an id, name, and status.")
            package = build_workflow_package(
                InterfaceEndpoint.PortDataType.TASK_FLOW_UPDATED,
                TaskFlowUpdated(
                    flow_id=snapshot.flow_id,
                    name=snapshot.name,
                    status=snapshot.status,
                    revision=int(snapshot.revision),
                    nodes=nodes,
                    module_id=module_id,
                ),
                source=Source.ORCHESTRATOR,
                session_id=snapshot.session_id,
                final=False,
            )
            self._event_publisher(package)
        except Exception as exc:  # noqa: BLE001
            self._errors[module_id] = str(exc)


def is_module_runtime_kind(runtime_kind: str) -> bool:
    """Return whether a persisted kind belongs to the reserved module namespace."""

    return bool(MODULE_KIND_PATTERN.fullmatch(str(runtime_kind)))


def discover_descriptors(
    *,
    official_root: Path | None = None,
    external_root: Path,
) -> tuple[ModuleDescriptor, ...]:
    """Discover both catalogs without constructing services or importing code."""

    official = _discover_official(official_root or _default_official_root())
    by_id = {descriptor.module_id: descriptor for descriptor in official}
    for descriptor in _discover_external(external_root):
        if descriptor.module_id in by_id:
            raise ModuleError(
                f"External module '{descriptor.module_id}' conflicts with an official module."
            )
        by_id[descriptor.module_id] = descriptor
    return tuple(by_id[module_id] for module_id in sorted(by_id))


def _last_error_of(unit: Any) -> str:
    """Ask one module unit for its optional `last_error()`; failing to answer is one."""

    report = getattr(unit, "last_error", None)
    if not callable(report):
        return ""
    try:
        error = report()
    except Exception as exc:  # noqa: BLE001
        return str(exc)
    return str(error) if error else ""


def _normalize_module_config(config: dict[str, Any] | None) -> dict[str, dict[str, Any]]:
    if config is None:
        return {}
    if not isinstance(config, dict):
        raise ModuleError("core.modules must be an object.")
    normalized: dict[str, dict[str, Any]] = {}
    for raw_id, raw_item in config.items():
        module_id = str(raw_id).strip().lower()
        if not MODULE_ID_PATTERN.fullmatch(module_id):
            raise ModuleError(f"Invalid module id in configuration: {raw_id}")
        if not isinstance(raw_item, dict):
            raise ModuleError(f"Module configuration for '{module_id}' must be an object.")
        enabled = raw_item.get("enabled", False)
        settings = raw_item.get("settings", {})
        if not isinstance(enabled, bool):
            raise ModuleError(f"Module '{module_id}' enabled must be a boolean.")
        if not isinstance(settings, dict):
            raise ModuleError(f"Module '{module_id}' settings must be an object.")
        normalized[module_id] = {"enabled": enabled, "settings": dict(settings)}
    return normalized


def _discover_official(root: Path) -> tuple[ModuleDescriptor, ...]:
    if not root.exists():
        return ()
    descriptors: list[ModuleDescriptor] = []
    for child in sorted(root.iterdir(), key=lambda path: path.name):
        module_id = child.name.lower()
        if (
            child.is_dir()
            and MODULE_ID_PATTERN.fullmatch(module_id)
            and child.joinpath("module.py").is_file()
        ):
            descriptors.append(
                ModuleDescriptor(
                    module_id=module_id,
                    source="official",
                    root=child.resolve(),
                    entrypoint="module.py:create_module",
                    version=_aiix_version(),
                    module_api=MODULE_API_VERSION,
                )
            )
    return tuple(descriptors)


def _discover_external(
    root: Path,
    *,
    required_ids: set[str] | None = None,
) -> tuple[ModuleDescriptor, ...]:
    if not root.exists():
        return ()
    descriptors: list[ModuleDescriptor] = []
    for child in sorted(root.iterdir(), key=lambda path: path.name):
        record_path = child / INSTALL_RECORD
        if not child.is_dir() or not record_path.is_file():
            continue
        try:
            payload = json.loads(record_path.read_text(encoding="utf-8"))
            module_id = str(payload["id"]).strip().lower()
            if module_id != child.name.lower() or not MODULE_ID_PATTERN.fullmatch(module_id):
                raise ValueError("module id does not match its install directory")
            descriptors.append(
                ModuleDescriptor(
                    module_id=module_id,
                    source="external",
                    root=child.resolve(),
                    entrypoint=str(payload["entrypoint"]),
                    version=str(payload.get("version", "0")),
                    module_api=str(payload.get("module_api", "")),
                    requires_aiix=str(payload.get("requires_aiix", "")),
                )
            )
        except (OSError, KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
            if required_ids is not None and child.name.lower() not in required_ids:
                continue
            raise ModuleError(f"Invalid module install record at '{record_path}': {exc}") from exc
    return tuple(descriptors)


def _load_symbol(descriptor: ModuleDescriptor):
    entrypoint, separator, symbol_name = descriptor.entrypoint.partition(":")
    if not separator or not entrypoint or not symbol_name:
        raise ModuleError(
            f"Module '{descriptor.module_id}' has an invalid entry point."
        )
    if entrypoint.endswith(".py"):
        source_root = (
            descriptor.root / "bundle"
            if descriptor.source == "external" and descriptor.root.joinpath("bundle").is_dir()
            else descriptor.root
        )
        path = (source_root / entrypoint).resolve()
        if source_root.resolve() not in path.parents or not path.is_file():
            raise ModuleError(
                f"Module '{descriptor.module_id}' entry point escapes or is missing."
            )
        module_name = f"_aiix_feature_modules.{descriptor.module_id}.entrypoint"
        _ensure_synthetic_package("_aiix_feature_modules", None)
        _ensure_synthetic_package(
            f"_aiix_feature_modules.{descriptor.module_id}", source_root
        )
        spec = importlib.util.spec_from_file_location(module_name, path)
        if spec is None or spec.loader is None:
            raise ModuleError(f"Could not load module entry point: {path}")
        imported = importlib.util.module_from_spec(spec)
        sys.modules[module_name] = imported
        spec.loader.exec_module(imported)
    else:
        for candidate in (
            descriptor.root / "site-packages",
            descriptor.root / "bundle",
            descriptor.root,
        ):
            if candidate.is_dir() and str(candidate) not in sys.path:
                sys.path.insert(0, str(candidate))
        imported = importlib.import_module(entrypoint)
    symbol = getattr(imported, symbol_name, None)
    if not callable(symbol):
        raise ModuleError(
            f"Module '{descriptor.module_id}' entry point symbol is not callable: "
            f"{symbol_name}"
        )
    return symbol


def _ensure_synthetic_package(name: str, root: Path | None) -> None:
    existing = sys.modules.get(name)
    if existing is not None:
        if root is not None:
            existing.__path__ = [str(root)]  # type: ignore[attr-defined]
        return
    package = types.ModuleType(name)
    package.__path__ = [] if root is None else [str(root)]  # type: ignore[attr-defined]
    package.__package__ = name
    sys.modules[name] = package


def _default_official_root() -> Path:
    return Path(__file__).resolve().parents[2] / "modules"


def _aiix_version() -> str:
    try:
        return importlib.metadata.version("aiix")
    except importlib.metadata.PackageNotFoundError:
        return "1.0.0"


def _modules_disabled_by_environment() -> bool:
    return os.getenv("AIIX_DISABLE_MODULES", "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


class ModuleToolConfirmationPolicy:
    """Ask the user before a module tool call when its module says to.

    Wraps the core policy. A module tool asks when its definition sets
    `requires_confirmation` or its confirmation hook returns a reason; every other
    call, and every module call the hook lets through, is decided by `inner`.
    """

    def __init__(
        self,
        inner: Any,
        modules: ModuleManager,
        session_workspace: Callable[[str], str | None],
    ) -> None:
        self._inner = inner
        self._modules = modules
        self._session_workspace = session_workspace

    def evaluate(
        self,
        tool_name: str,
        arguments: dict[str, object],
        tool_definition: Any,
        *,
        session_id: str | None = None,
    ) -> Any:
        from aiix.runtime.tool_policy import ToolCallPolicyDecision

        workspace: str | None = None
        if session_id:
            try:
                workspace = self._session_workspace(session_id)
            except Exception:  # noqa: BLE001
                workspace = None
        reason = self._modules.confirmation_for(
            ToolConfirmationRequest(
                tool_name=tool_name,
                arguments=dict(arguments),
                session_id=session_id,
                session_workspace=workspace,
            )
        )
        if reason is not None:
            return ToolCallPolicyDecision(
                requires_confirmation=True,
                confirmation_options=["approve", "reject"],
                reason=reason,
            )
        return self._inner.evaluate(
            tool_name, arguments, tool_definition, session_id=session_id
        )
