"""Build and dump canonical contexts for persisted session agents."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from aiix.bootstrap import build_application
from aiix.config.prompt_collection import PromptCollection
from aiix.domain.inference import (
    CanonicalInferenceContext,
    CanonicalMessage,
    CanonicalToolCall,
    InformationMetadata,
    InferenceOrigin,
    InferenceTarget,
)
from aiix.orchestration.workspace import Workspace, load_core_config
from aiix.runtime.agentic_context_engineering import AgenticContextEngineer
from aiix.runtime.tool_gateway import DisabledToolGateway

# The dump reconstructs each agent's advertised surface from the shared execution
# registry, so it must subtract what a child agent never receives. Topic tools are
# main-transcript-only: a subagent is already an isolated context whose compact
# completion is the only thing that crosses back, so topic structure inside one
# would describe nothing.
_SUBAGENT_EXCLUDED_TOOLS = frozenset(
    {"start_subagent", "topic_expand", "topic_close", "topic_return"}
)


def _canonical_message(message: Any) -> CanonicalMessage:
    """Convert one persisted message into canonical inference form."""

    tool_calls: list[CanonicalToolCall] = []
    for raw_tool_call in message.tool_calls:
        raw_sys = raw_tool_call.get("sys", {})
        arguments = raw_tool_call.get("arguments", {})
        tool_calls.append(
            CanonicalToolCall(
                sys=InformationMetadata(
                    info_id=str(raw_sys.get("info_id", "")),
                    parent_id=(
                        str(raw_sys["parent_id"])
                        if raw_sys.get("parent_id") is not None
                        else None
                    ),
                ),
                name=str(raw_tool_call.get("name", "")),
                arguments=dict(arguments) if isinstance(arguments, dict) else {},
            )
        )
    return CanonicalMessage(
        sys=message.sys,
        role=message.role,
        content=message.content,
        origin=message.origin,
        kind=message.kind,
        name=message.name,
        tool_calls=tuple(tool_calls),
    )


def _appended_info_id(runtime_id: str, messages: list[CanonicalMessage]) -> str:
    """Return a deterministic unused ID for an ephemeral appended message."""

    existing_ids = {message.sys.info_id for message in messages}
    base = f"info_appended_{runtime_id}"
    candidate = base
    suffix = 2
    while candidate in existing_ids:
        candidate = f"{base}_{suffix}"
        suffix += 1
    return candidate


def build_session_canonical_contexts(
    workspace: Path,
    session_id: str,
) -> list[CanonicalInferenceContext]:
    """Build one canonical provider-neutral context for every session agent."""

    resolved_workspace = workspace.expanduser().resolve()
    normalized_session_id = session_id.removesuffix(".json").strip()
    if not normalized_session_id:
        raise ValueError("The session id must not be empty.")

    # Read-only: a throwaway application over a workspace the real one may still be
    # using. Safe by construction now — building an application does not recover
    # runtimes, so there is no way for this to declare the live application's runtimes
    # lost. It used to need `recover_runtimes=False` to say so.
    core_config = load_core_config(Workspace(resolved_workspace))
    application = build_application(
        data_root=resolved_workspace,
        tool_gateway=DisabledToolGateway(),
        agent_defaults=(
            core_config.get("agent")
            if isinstance(core_config.get("agent"), dict)
            else None
        ),
        model_defaults=(
            core_config.get("models")
            if isinstance(core_config.get("models"), dict)
            else None
        ),
        shell_defaults=(
            core_config.get("shell")
            if isinstance(core_config.get("shell"), dict)
            else None
        ),
        runtime_defaults=(
            core_config.get("runtime")
            if isinstance(core_config.get("runtime"), dict)
            else None
        ),
        modules_config=(
            core_config.get("modules")
            if isinstance(core_config.get("modules"), dict)
            else None
        ),
    )
    try:
        session = application.session_service.get_session(normalized_session_id)
        context_engineer = AgenticContextEngineer(
            prompt_collection=PromptCollection(),
            memory_service=application.memory_service,
            module_manager=application.module_manager,
        )
        all_tool_definitions = application.exec_tool_registry.list_definitions()
        contexts: list[CanonicalInferenceContext] = []
        for agent in session.agents.values():
            messages = [_canonical_message(message) for message in agent.messages]
            if agent.appended_message:
                messages.append(
                    CanonicalMessage(
                        sys=InformationMetadata(
                            info_id=_appended_info_id(agent.runtime_id, messages),
                            parent_id=(messages[-1].sys.info_id if messages else None),
                        ),
                        role="user",
                        origin="system",
                        content=agent.appended_message,
                    )
                )
            tools = all_tool_definitions
            if agent.runtime_id == session.main_runtime_id:
                tools = [
                    tool
                    for tool in all_tool_definitions
                    if tool.name not in {"apply_patch", "yield_control"}
                ]
            else:
                tools = [
                    tool
                    for tool in all_tool_definitions
                    if tool.name not in _SUBAGENT_EXCLUDED_TOOLS
                ]
            contexts.append(
                context_engineer.prepare_context(
                    origin=InferenceOrigin(
                        session_id=session.session_id,
                        runtime_id=agent.runtime_id,
                        agent_area=agent.agent_area,
                        workspace=agent.workspace,
                        parent_runtime_id=agent.parent_runtime_id,
                    ),
                    target=InferenceTarget(
                        model=agent.model,
                        adapter_type=agent.adapter_type,
                        credential_name=agent.credential_name,
                    ),
                    messages=messages,
                    tools=tools,
                    session_config=agent.config,
                )
            )
        return contexts
    finally:
        application.stop()


def build_session_inference_context(
    workspace: Path,
    session_id: str,
) -> list[dict[str, Any]]:
    """Return serialized canonical contexts for all agents in one session."""

    return [
        context.to_dict()
        for context in build_session_canonical_contexts(workspace, session_id)
    ]


def dump_session_inference_context(
    workspace: Path,
    session_id: str,
    destination: Path,
) -> Path:
    """Write only canonical contexts for all agents as formatted JSON."""

    payload = build_session_inference_context(workspace, session_id)
    resolved_destination = destination.expanduser().resolve()
    resolved_destination.parent.mkdir(parents=True, exist_ok=True)
    resolved_destination.write_text(
        json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    return resolved_destination
