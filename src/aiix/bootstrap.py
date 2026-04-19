"""Application wiring helpers for the aiix prototype."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from aiix.application.run_service import RunService
from aiix.application.session_service import SessionService
from aiix.config.session_config import SessionConfigManager
from aiix.runtime.agent import AgentRuntime
from aiix.runtime.model_gateway import OpenAIModelGateway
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
    model_gateway: OpenAIModelGateway
    runtime: AgentRuntime


def build_application(data_root: Path | None = None) -> ApplicationContext:
    """Create the default application wiring for the local prototype."""

    resolved_data_root = data_root or (Path.cwd() / "data")
    storage = FilesystemStorageProvider(resolved_data_root)
    secret_store = InMemorySecretStore()
    config_manager = SessionConfigManager(secret_store)
    session_service = SessionService(storage=storage, config_manager=config_manager)
    run_service = RunService(storage=storage)
    model_gateway = OpenAIModelGateway(secret_store=secret_store)
    runtime = AgentRuntime(
        session_service=session_service,
        run_service=run_service,
        model_gateway=model_gateway,
        tool_registry=build_default_tool_registry(),
    )
    return ApplicationContext(
        storage=storage,
        secret_store=secret_store,
        config_manager=config_manager,
        session_service=session_service,
        run_service=run_service,
        model_gateway=model_gateway,
        runtime=runtime,
    )
