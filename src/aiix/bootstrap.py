"""Application wiring helpers for the aiix prototype."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from typing import TYPE_CHECKING

from aiix.config.agent_profiles import AgentProfileRegistry
from aiix.config.models import ModelCatalog
from aiix.config.prompt_collection import PromptCollection
from aiix.config.session_config import SessionConfigManager
from aiix.config.subagent_profiles import SubagentProfileRegistry
from aiix.orchestration.run_service import RunService
from aiix.orchestration.session_service import SessionService
from aiix.orchestration.workspace import default_core_config
from aiix.runtime.agent import AgentRuntime
from aiix.runtime.agentic_context_engineering import AgenticContextEngineer
from aiix.runtime.anthropic_gateway import AnthropicModelGateway
from aiix.runtime.delegate_tool import build_delegate_tool
from aiix.runtime.memory import SimpleMemoryService
from aiix.runtime.mock_gateway import MockModelGateway
from aiix.runtime.model_gateway import (
    ModelGateway,
    OpenAIChatCompletionModelGateway,
    OpenAIResponseModelGateway,
    RoutingModelGateway,
)
from aiix.runtime.subagent import SubagentService
from aiix.runtime.tool_gateway import ToolGateway
from aiix.runtime.tool_policy import ShellCommandPolicy
from aiix.runtime.tool_registry import ToolRegistry
from aiix.runtime.triage import AgentTriageService
from aiix.runtime.shell_tool import build_default_tool_registry
from aiix.security.secret_store import InMemorySecretStore
from aiix.storage.filesystem import FilesystemStorageProvider
from aiix.unit import UnitStatus, UnitStatusCode

if TYPE_CHECKING:
    from aiix.orchestration.event_bus import EventBus
    from aiix.orchestration.orchestrator import Orchestrator


@dataclass(slots=True)
class ApplicationContext:
    """Hold the shared application services used by the prototype."""

    storage: FilesystemStorageProvider
    secret_store: InMemorySecretStore
    config_manager: SessionConfigManager
    session_service: SessionService
    run_service: RunService
    model_gateway: ModelGateway
    triage_service: AgentTriageService
    memory_service: SimpleMemoryService
    subagent_service: SubagentService
    runtime: AgentRuntime
    agent_runtimes: tuple[AgentRuntime, ...]
    agent_tool_registries: tuple[ToolRegistry, ...]
    # The registry the orchestrator executes tools from (shell + delegate). The
    # major runtime advertises these same definitions to its model; execution is
    # routed here through the tool gateway.
    exec_tool_registry: ToolRegistry

    def unit_statuses(self) -> dict[str, dict[str, str]]:
        """Return health for the workspace-bound backend units."""

        def status_of(unit) -> dict[str, str]:
            check = getattr(unit, "check_status", None)
            status = check() if callable(check) else UnitStatus(UnitStatusCode.GOOD)
            return status.to_dict()

        return {
            "agent_runtime": status_of(self.runtime),
            "storage_service": status_of(self.storage),
            "memory_system": status_of(self.memory_service),
            "model_gateway": status_of(self.model_gateway),
            "tool_runtime": status_of(self.exec_tool_registry),
        }

    def stop(self) -> None:
        """Stop workspace-bound units in dependency order."""

        for runtime in self.agent_runtimes:
            runtime.stop()
        for registry in self.agent_tool_registries:
            registry.stop()
        self.exec_tool_registry.stop()
        stop_gateway = getattr(self.model_gateway, "stop", None)
        if callable(stop_gateway):
            stop_gateway()
        self.memory_service.stop()
        self.storage.stop()

    def start(self) -> None:
        """Start or restart workspace-bound units in dependency order."""

        self.storage.start()
        self.memory_service.start()
        start_gateway = getattr(self.model_gateway, "start", None)
        if callable(start_gateway):
            start_gateway()
        self.exec_tool_registry.start()
        for registry in self.agent_tool_registries:
            registry.start()
        for runtime in self.agent_runtimes:
            runtime.start()


def build_application(
    data_root: Path | None = None,
    model_gateway: ModelGateway | None = None,
    tool_gateway: "ToolGateway | None" = None,
    agent_defaults: dict | None = None,
    model_defaults: dict | None = None,
) -> ApplicationContext:
    """Create the default application wiring for the local prototype.

    A `model_gateway` override may be supplied so tests can inject a recording or
    custom gateway while keeping the rest of the wiring identical to production.

    `tool_gateway` selects how the runtimes execute tools. When omitted, each
    runtime defaults to a `LocalToolGateway` over its own registry (direct,
    in-thread execution — used by standalone callers and tests). The orchestrator
    passes a `BusToolGateway` so tool calls invert back through the `EventBus`.
    """

    env_data_root = os.getenv("AIIX_DATA_ROOT")
    if data_root is not None:
        resolved_data_root = data_root
    elif env_data_root:
        resolved_data_root = Path(env_data_root)
    else:
        resolved_data_root = Path.cwd() / "data"
    storage = FilesystemStorageProvider(resolved_data_root)
    secret_store = InMemorySecretStore()
    prompt_collection = PromptCollection()
    profile_registry = AgentProfileRegistry(prompt_collection=prompt_collection)
    subagent_profile_registry = SubagentProfileRegistry(prompt_collection=prompt_collection)
    bundled_core = default_core_config()
    resolved_model_defaults = (
        model_defaults
        if model_defaults is not None
        else bundled_core.get("models", {})
    )
    model_catalog = ModelCatalog(
        resolved_model_defaults if isinstance(resolved_model_defaults, dict) else {}
    )
    config_manager = SessionConfigManager(
        secret_store,
        prompt_collection=prompt_collection,
        agent_defaults=agent_defaults,
        model_catalog=model_catalog,
    )
    session_service = SessionService(
        storage=storage,
        config_manager=config_manager,
        workspace=str(resolved_data_root),
    )
    run_service = RunService(storage=storage)
    memory_service = SimpleMemoryService(storage=storage)
    if model_gateway is not None:
        resolved_model_gateway: ModelGateway = model_gateway
    elif os.getenv("AIIX_MODEL_BACKEND") == "mock":
        resolved_model_gateway = MockModelGateway()
    else:
        openai_chat_completion_gateway = OpenAIChatCompletionModelGateway(
            secret_store=secret_store
        )
        openai_response_gateway = OpenAIResponseModelGateway(secret_store=secret_store)
        anthropic_gateway = AnthropicModelGateway(secret_store=secret_store)
        default_model = str(
            (agent_defaults or bundled_core.get("agent", {})).get("model", "gpt-4.1-mini")
        )
        resolved_model_gateway = RoutingModelGateway(
            catalog=model_catalog,
            adapters={
                "openai_chat_completion": openai_chat_completion_gateway,
                "openai_response": openai_response_gateway,
                # Existing workspace files used this adapter name before the API
                # split. Keep it as a Chat Completions compatibility alias.
                "openai": openai_chat_completion_gateway,
                "anthropic": anthropic_gateway,
            },
            default_model=default_model,
        )
    triage_service = AgentTriageService(
        model_gateway=resolved_model_gateway,
        profile_registry=profile_registry,
        prompt_collection=prompt_collection,
    )

    # One shell policy is shared by the major runtime and the subagent runtime so
    # read-only commands execute directly in both contexts.
    shell_policy = ShellCommandPolicy()

    # The subagent reuses a full AgentRuntime with shell and structured patch
    # tools (but no delegate tool, which is the recursion guard). Memory stays
    # disabled so it is a stateless worker whose behavior comes from its profile.
    subagent_tool_registry = build_default_tool_registry()
    subagent_runtime = AgentRuntime(
        session_service=session_service,
        run_service=run_service,
        model_gateway=resolved_model_gateway,
        tool_registry=subagent_tool_registry,
        context_engineer=AgenticContextEngineer(
            prompt_collection=prompt_collection,
            memory_service=None,
        ),
        memory_service=None,
        tool_call_policy=shell_policy,
        tool_gateway=tool_gateway,
    )
    subagent_service = SubagentService(
        subagent_runtime=subagent_runtime,
        session_service=session_service,
        profile_registry=subagent_profile_registry,
    )

    # The execution registry is a superset because it handles inverted calls for
    # both runtimes. The major agent advertises only shell + delegation; the
    # coding subagent additionally advertises apply_patch.
    exec_tool_registry = build_default_tool_registry()
    delegate_definition, delegate_handler = build_delegate_tool(subagent_service)
    exec_tool_registry.register(delegate_definition, delegate_handler)
    main_tool_registry = build_default_tool_registry(include_apply_patch=False)
    main_tool_registry.register(delegate_definition, delegate_handler)

    runtime = AgentRuntime(
        session_service=session_service,
        run_service=run_service,
        model_gateway=resolved_model_gateway,
        tool_registry=main_tool_registry,
        context_engineer=AgenticContextEngineer(
            prompt_collection=prompt_collection,
            memory_service=memory_service,
        ),
        memory_service=memory_service,
        tool_call_policy=shell_policy,
        tool_gateway=tool_gateway,
    )
    return ApplicationContext(
        storage=storage,
        secret_store=secret_store,
        config_manager=config_manager,
        session_service=session_service,
        run_service=run_service,
        model_gateway=resolved_model_gateway,
        triage_service=triage_service,
        memory_service=memory_service,
        subagent_service=subagent_service,
        runtime=runtime,
        agent_runtimes=(runtime, subagent_runtime),
        agent_tool_registries=(main_tool_registry, subagent_tool_registry),
        exec_tool_registry=exec_tool_registry,
    )


def build_orchestrator(
    model_gateway: ModelGateway | None = None,
    bus: "EventBus | None" = None,
) -> "tuple[Orchestrator, EventBus]":
    """Wire the in-process orchestration layer with full tool inversion.

    Creates (or reuses) the shared `EventBus` and returns an **uninitialized**
    orchestrator: its services are built only once a `request.workspace.init`
    establishes the workspace, so storage and config are always bound to a real
    workspace folder. Tool calls round-trip through the bus via `BusToolGateway`.
    """

    from aiix.orchestration.event_bus import EventBus
    from aiix.orchestration.orchestrator import BusToolGateway, Orchestrator, PendingToolExecs

    shared_bus = bus or EventBus()
    pending = PendingToolExecs()
    tool_gateway = BusToolGateway(shared_bus, pending)

    def context_factory(workspace, core_config: dict) -> ApplicationContext:
        """Build the services bound to one workspace and its `core` config."""

        agent_defaults = core_config.get("agent")
        model_defaults = core_config.get("models")
        return build_application(
            data_root=workspace.root,
            model_gateway=model_gateway,
            tool_gateway=tool_gateway,
            agent_defaults=agent_defaults if isinstance(agent_defaults, dict) else None,
            model_defaults=model_defaults if isinstance(model_defaults, dict) else None,
        )

    orchestrator = Orchestrator(context_factory, shared_bus, pending)
    return orchestrator, shared_bus
