"""Application wiring helpers for the aiix prototype."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from typing import TYPE_CHECKING

from aiix.config.agent_profiles import AgentProfileRegistry
from aiix.config.prompt_collection import PromptCollection
from aiix.config.session_config import SessionConfigManager
from aiix.config.subagent_profiles import SubagentProfileRegistry
from aiix.orchestration.run_service import RunService
from aiix.orchestration.session_service import SessionService
from aiix.runtime.agent import AgentRuntime
from aiix.runtime.agentic_context_engineering import AgenticContextEngineer
from aiix.runtime.delegate_tool import build_delegate_tool
from aiix.runtime.memory import SimpleMemoryService
from aiix.runtime.mock_gateway import MockModelGateway
from aiix.runtime.model_gateway import ModelGateway, OpenAIModelGateway
from aiix.runtime.subagent import SubagentService
from aiix.runtime.tool_gateway import ToolGateway
from aiix.runtime.tool_policy import ShellCommandPolicy
from aiix.runtime.tool_registry import ToolRegistry
from aiix.runtime.triage import AgentTriageService
from aiix.runtime.shell_tool import build_default_tool_registry
from aiix.security.secret_store import InMemorySecretStore
from aiix.storage.filesystem import FilesystemStorageProvider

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
    # The registry the orchestrator executes tools from (shell + delegate). The
    # major runtime advertises these same definitions to its model; execution is
    # routed here through the tool gateway.
    exec_tool_registry: ToolRegistry


def build_application(
    data_root: Path | None = None,
    model_gateway: ModelGateway | None = None,
    tool_gateway: "ToolGateway | None" = None,
    agent_defaults: dict | None = None,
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
    config_manager = SessionConfigManager(
        secret_store,
        prompt_collection=prompt_collection,
        agent_defaults=agent_defaults,
    )
    session_service = SessionService(storage=storage, config_manager=config_manager)
    run_service = RunService(storage=storage)
    memory_service = SimpleMemoryService(storage=storage)
    if model_gateway is not None:
        resolved_model_gateway: ModelGateway = model_gateway
    elif os.getenv("AIIX_MODEL_BACKEND") == "mock":
        resolved_model_gateway = MockModelGateway()
    else:
        resolved_model_gateway = OpenAIModelGateway(secret_store=secret_store)
    triage_service = AgentTriageService(
        model_gateway=resolved_model_gateway,
        profile_registry=profile_registry,
        prompt_collection=prompt_collection,
    )

    # One shell policy is shared by the major runtime and the subagent runtime so
    # read-only commands execute directly in both contexts.
    shell_policy = ShellCommandPolicy()

    # The subagent reuses a full AgentRuntime, but with a shell-only tool set (no
    # delegate tool: recursion guard) and memory disabled so it stays a stateless
    # worker. Its behavior is driven entirely by the profile-derived session it is
    # given by SubagentService.
    subagent_runtime = AgentRuntime(
        session_service=session_service,
        run_service=run_service,
        model_gateway=resolved_model_gateway,
        tool_registry=build_default_tool_registry(),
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

    # The major agent gets shell plus the delegate tool. This same registry is the
    # orchestrator's execution registry: the major runtime advertises its
    # definitions to the model, and inverted tool calls execute against it.
    exec_tool_registry = build_default_tool_registry()
    delegate_definition, delegate_handler = build_delegate_tool(subagent_service)
    exec_tool_registry.register(delegate_definition, delegate_handler)

    runtime = AgentRuntime(
        session_service=session_service,
        run_service=run_service,
        model_gateway=resolved_model_gateway,
        tool_registry=exec_tool_registry,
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
        return build_application(
            data_root=workspace.root,
            model_gateway=model_gateway,
            tool_gateway=tool_gateway,
            agent_defaults=agent_defaults if isinstance(agent_defaults, dict) else None,
        )

    orchestrator = Orchestrator(context_factory, shared_bus, pending)
    return orchestrator, shared_bus
