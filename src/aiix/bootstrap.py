"""Application wiring helpers for the aiix prototype."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from aiix.application.run_service import RunService
from aiix.application.session_service import SessionService
from aiix.config.agent_profiles import AgentProfileRegistry
from aiix.config.prompt_collection import PromptCollection
from aiix.config.session_config import SessionConfigManager
from aiix.runtime.agent import AgentRuntime
from aiix.runtime.agentic_context_engineering import AgenticContextEngineer
from aiix.runtime.memory import SimpleMemoryService
from aiix.runtime.mock_gateway import MockModelGateway
from aiix.runtime.model_gateway import ModelGateway, OpenAIModelGateway
from aiix.runtime.tool_policy import AllowAllToolCallPolicy
from aiix.runtime.triage import AgentTriageService
from aiix.runtime.shell_tool import build_default_tool_registry
from aiix.security.secret_store import InMemorySecretStore
from aiix.storage.filesystem import FilesystemStorageProvider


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
    runtime: AgentRuntime


def build_application(data_root: Path | None = None) -> ApplicationContext:
    """Create the default application wiring for the local prototype."""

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
    config_manager = SessionConfigManager(secret_store, prompt_collection=prompt_collection)
    session_service = SessionService(storage=storage, config_manager=config_manager)
    run_service = RunService(storage=storage)
    memory_service = SimpleMemoryService(storage=storage)
    if os.getenv("AIIX_MODEL_BACKEND") == "mock":
        model_gateway = MockModelGateway()
    else:
        model_gateway = OpenAIModelGateway(secret_store=secret_store)
    triage_service = AgentTriageService(
        model_gateway=model_gateway,
        profile_registry=profile_registry,
        prompt_collection=prompt_collection,
    )
    runtime = AgentRuntime(
        session_service=session_service,
        run_service=run_service,
        model_gateway=model_gateway,
        tool_registry=build_default_tool_registry(),
        context_engineer=AgenticContextEngineer(
            prompt_collection=prompt_collection,
            memory_service=memory_service,
        ),
        memory_service=memory_service,
        tool_call_policy=AllowAllToolCallPolicy(),
    )
    return ApplicationContext(
        storage=storage,
        secret_store=secret_store,
        config_manager=config_manager,
        session_service=session_service,
        run_service=run_service,
        model_gateway=model_gateway,
        triage_service=triage_service,
        memory_service=memory_service,
        runtime=runtime,
    )
