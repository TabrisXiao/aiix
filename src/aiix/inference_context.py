"""Regenerate model-facing context for a persisted aiix session."""

from __future__ import annotations

import json
from dataclasses import asdict
from pathlib import Path
from typing import Any

from aiix.bootstrap import build_application
from aiix.config.models import ModelCatalog
from aiix.config.prompt_collection import PromptCollection
from aiix.orchestration.workspace import Workspace, load_core_config
from aiix.runtime.agentic_context_engineering import AgenticContextEngineer
from aiix.runtime.anthropic_gateway import AnthropicModelGateway
from aiix.runtime.model_gateway import (
    ModelMessage,
    OpenAIModelGateway,
    RequestedToolCall,
)


def _to_model_message(message: Any) -> ModelMessage:
    """Convert a persisted message using AgentRuntime's model-facing shape."""

    return ModelMessage(
        role=message.role,
        content=message.content,
        tool_call_id=message.tool_call_id,
        name=message.name,
        tool_calls=[
            RequestedToolCall(
                id=str(tool_call.get("id", "")),
                name=str(tool_call.get("name", "")),
                arguments=(
                    dict(tool_call.get("arguments", {}))
                    if isinstance(tool_call.get("arguments"), dict)
                    else {}
                ),
            )
            for tool_call in message.tool_calls
        ],
    )


def _provider_request(
    *,
    adapter_type: str,
    model: str,
    secret_name: str,
    secret_store: Any,
    system_prompt: str,
    messages: list[ModelMessage],
    tools: list[Any],
) -> dict[str, Any]:
    """Build the exact adapter payload without sending it."""

    if adapter_type == "anthropic":
        gateway = AnthropicModelGateway(
            secret_store=secret_store,
            model=model,
            secret_name=secret_name,
        )
        return gateway.build_request_payload(
            messages=messages,
            tools=tools,
            system_prompt=system_prompt,
            model=model,
        )
    if adapter_type == "openai":
        gateway = OpenAIModelGateway(
            secret_store=secret_store,
            model=model,
            secret_name=secret_name,
        )
        return gateway.build_request_payload(
            messages=messages,
            tools=tools,
            system_prompt=system_prompt,
            model=model,
        )
    raise ValueError(f"Unsupported model adapter: {adapter_type}")


def build_session_inference_context(
    workspace: Path,
    session_id: str,
    *,
    appended_message: str | None = None,
    view: str = "all",
) -> dict[str, Any]:
    """Return regenerated prepared/provider context for one durable session.

    No model request is made and no session data is changed. ``appended_message``
    is added only to the in-memory conversation to simulate the next inference.
    """

    if view not in {"all", "prepared", "provider"}:
        raise ValueError(f"Unsupported context view: {view}")

    resolved_workspace = workspace.expanduser().resolve()
    normalized_session_id = session_id.removesuffix(".json").strip()
    if not normalized_session_id:
        raise ValueError("The session id must not be empty.")

    application = build_application(data_root=resolved_workspace)
    try:
        session = application.session_service.get_session(normalized_session_id)
        messages = [_to_model_message(message) for message in session.messages]
        if isinstance(appended_message, str) and appended_message.strip():
            messages.append(ModelMessage(role="user", content=appended_message.strip()))

        context_engineer = AgenticContextEngineer(
            prompt_collection=PromptCollection(),
            memory_service=application.memory_service,
        )
        prepared = context_engineer.prepare_context(
            session_id=session.session_id,
            messages=messages,
            session_config=session.session_config,
        )

        core_config = load_core_config(Workspace(resolved_workspace))
        raw_models = core_config.get("models", {})
        catalog = ModelCatalog(raw_models if isinstance(raw_models, dict) else {})
        model = str(session.session_config.get("model", "")).strip()
        backend = catalog.require(model)
        tools = application.exec_tool_registry.list_definitions()

        output: dict[str, Any] = {
            "session": {
                "session_id": session.session_id,
                "title": session.title,
                "workspace": str(resolved_workspace),
                "model": model,
                "adapter_type": backend.adapter_type,
                "credential_name": backend.credential_name,
                "appended_message": (
                    appended_message.strip() if appended_message else None
                ),
            }
        }
        if view in {"all", "prepared"}:
            output["prepared_context"] = {
                "system_prompt": prepared.system_prompt,
                "messages": [asdict(message) for message in prepared.messages],
            }
            output["tool_definitions"] = [asdict(tool) for tool in tools]
        if view in {"all", "provider"}:
            output["provider_request"] = _provider_request(
                adapter_type=backend.adapter_type,
                model=model,
                secret_name=backend.credential_name,
                secret_store=application.secret_store,
                system_prompt=prepared.system_prompt,
                messages=prepared.messages,
                tools=tools,
            )
        return output
    finally:
        application.stop()


def dump_session_inference_context(
    workspace: Path,
    session_id: str,
    destination: Path,
) -> Path:
    """Write one session's full inference context as formatted JSON."""

    payload = build_session_inference_context(workspace, session_id)
    resolved_destination = destination.expanduser().resolve()
    resolved_destination.parent.mkdir(parents=True, exist_ok=True)
    resolved_destination.write_text(
        json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    return resolved_destination
