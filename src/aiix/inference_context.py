"""Build and dump context snapshots for persisted session agents."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from aiix.bootstrap import ApplicationContext, build_application
from aiix.config.agent_areas import AgentAreaRegistryError, select_area_tools
from aiix.runtime.iteration_limit import REQUEST_MORE_ITERATIONS_NAME
from aiix.runtime.memory_tools import MEMORY_TOOL_GROUP
from aiix.config.prompt_collection import PromptCollection
from aiix.domain.context_snapshot import ContextSnapshot
from aiix.domain.inference import (
    CanonicalMessage,
    CanonicalToolCall,
    InformationMetadata,
    InferenceOrigin,
    InferenceTarget,
)
from aiix.config.session_config import TOPIC_CONTEXT_ENGINE
from aiix.orchestration.session_service import SessionService
from aiix.orchestration.workspace import Workspace, load_core_config
from aiix.runtime.agentic_context_engineering import AgenticContextEngineer
from aiix.runtime.model_gateway import build_provider_request_payload
from aiix.runtime.tool_gateway import DisabledToolGateway
from aiix.security.secret_store import InMemorySecretStore
from aiix.runtime.topic_context import TopicContextComposer


def _advertised_tools(
    application: ApplicationContext,
    session: Any,
    agent: Any,
) -> list[Any]:
    """Rebuild the tool surface one agent's model was actually shown.

    Two things decide it, and the dump has to reproduce both or it reports a
    roster that never existed. First the audience picks the registry: a subagent
    carries the internet tools and `apply_patch` but no delegation, and only the
    main agent's registry holds the topic tools. Then the agent's working area
    narrows that registry to its own tool groups, exactly as the live runtime
    does in `AgentRuntime.list_tool_definitions`, which also hides the memory
    tools from an agent whose memory is off.
    """

    registry = (
        application.main_tool_registry
        if agent.runtime_id == session.main_runtime_id
        else application.subagent_tool_registry
    )
    # The budget request is offered only in the self-check at the iteration limit.
    definitions = [
        definition
        for definition in registry.list_definitions()
        if definition.name != REQUEST_MORE_ITERATIONS_NAME
    ]
    if not bool((agent.config or {}).get("enable_memory", True)):
        definitions = [
            definition
            for definition in definitions
            if definition.tool_group != MEMORY_TOOL_GROUP
        ]
    if not agent.agent_area:
        return definitions
    try:
        area = application.area_registry.get_area(agent.agent_area)
    except AgentAreaRegistryError:
        # A transcript can outlive the area catalog that produced it. Report the
        # unnarrowed registry rather than failing the dump; a diagnostic that
        # refuses to open is worse than one that over-reports.
        return definitions
    return select_area_tools(definitions, area)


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


def build_session_context_snapshots(
    workspace: Path,
    session_id: str,
) -> list[ContextSnapshot]:
    """Build one context snapshot for every session agent."""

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
        engine_defaults=core_config.get("engine"),
        memory_defaults=core_config.get("memory"),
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
        composer = (
            TopicContextComposer(application.topic_service)
            if SessionService.session_agent_engine(session) == TOPIC_CONTEXT_ENGINE
            else None
        )
        context_engineer = AgenticContextEngineer(
            prompt_collection=PromptCollection(),
            memory_service=application.memory_service,
            module_manager=application.module_manager,
        )
        contexts: list[ContextSnapshot] = []
        for agent in session.agents.values():
            frame = None
            source_messages = agent.messages
            if composer is not None and agent.runtime_id == session.main_runtime_id:
                # Reproduce what the engine would assemble: the active topic's
                # thread, not the flat transcript. The guidance block is written per
                # turn, so the dump replays the most recent turn's signature to show
                # the narration the last inference actually carried.
                source_messages = composer.thread(session)
                last_turn = next(
                    (
                        decision.turn_signature
                        for decision in reversed(session.main_context_graph().decisions)
                        if decision.turn_signature
                    ),
                    None,
                )
                frame = composer.compose(session, turn_signature=last_turn)
            messages = [_canonical_message(message) for message in source_messages]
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
            tools = _advertised_tools(application, session, agent)
            graph = agent.context_graph
            scope = frame.active_topic_id if frame is not None else None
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
                    frame=frame,
                    # The dump shows the *next* inference: a new turn whose boundary
                    # lies after every stored message, so everything may fold.
                    graph=graph,
                    compaction=graph.compaction(scope) if graph is not None else None,
                )
            )
        return contexts
    finally:
        application.stop()


def build_session_inference_context(
    workspace: Path,
    session_id: str,
) -> list[dict[str, Any]]:
    """Return serialized context snapshots for all agents in one session."""

    return [
        context.to_dict()
        for context in build_session_context_snapshots(workspace, session_id)
    ]


def dump_session_inference_context(
    workspace: Path,
    session_id: str,
    destination: Path,
) -> Path:
    """Write only context snapshots for all agents as formatted JSON."""

    return _write_json(
        destination, build_session_inference_context(workspace, session_id)
    )


def build_session_model_payloads(
    workspace: Path,
    session_id: str,
) -> list[dict[str, Any]]:
    """Return the provider request body each agent's next inference would send.

    This is one step past the snapshot dump: every context is translated by the
    adapter its own model selects, so the result is the JSON the API would receive
    rather than the provider-neutral record behind it. Nothing is sent, and a model
    whose adapter cannot be resolved reports that instead of failing the dump.
    """

    secret_store = InMemorySecretStore()
    payloads: list[dict[str, Any]] = []
    for context in build_session_context_snapshots(workspace, session_id):
        entry: dict[str, Any] = {
            "session_id": context.origin.session_id,
            "runtime_id": context.origin.runtime_id,
            "agent_area": context.origin.agent_area,
            "model": context.target.model,
            "adapter_type": context.target.adapter_type,
        }
        try:
            entry["request"] = build_provider_request_payload(context, secret_store)
        except Exception as error:  # noqa: BLE001 - report, never fail the dump
            entry["error"] = str(error)
        payloads.append(entry)
    return payloads


def build_session_topic_context(
    workspace: Path,
    session_id: str,
) -> dict[str, Any]:
    """Return the topic frame the next main-agent inference would carry.

    Two layers, because debugging a topic session means comparing them: `frame`
    is what the engine hands the model - the active thread's message ids and the
    rendered index, results, and guidance blocks - and `state` is the stored
    graph those were derived from.

    A session not running the topic context engine has no frame to show, and
    raises rather than writing a file that would only ever say "not applicable".
    """

    resolved_workspace = workspace.expanduser().resolve()
    normalized_session_id = session_id.removesuffix(".json").strip()
    if not normalized_session_id:
        raise ValueError("The session id must not be empty.")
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
        modules_config=(
            core_config.get("modules")
            if isinstance(core_config.get("modules"), dict)
            else None
        ),
    )
    try:
        session = application.session_service.get_session(normalized_session_id)
        engine = SessionService.session_agent_engine(session)
        if engine != TOPIC_CONTEXT_ENGINE:
            raise ValueError(
                f"Session {normalized_session_id} runs the '{engine}' engine; "
                f"a topic context exists only under '{TOPIC_CONTEXT_ENGINE}'."
            )
        composer = TopicContextComposer(application.topic_service)
        # Guidance is written per turn rather than stored, so the dump replays the
        # most recent recorded turn to show the narration the last inference had.
        state = session.main_context_graph()
        last_turn = next(
            (
                decision.turn_signature
                for decision in reversed(state.decisions if state else ())
                if decision.turn_signature
            ),
            None,
        )
        frame = composer.compose(session, turn_signature=last_turn)
        if frame is None:
            raise ValueError(
                f"Session {normalized_session_id} has no active topic yet; "
                "its graph is unseeded, so there is no frame to dump."
            )
        return {
            "schema_version": 1,
            "session_id": session.session_id,
            "engine": engine,
            "replayed_turn_signature": last_turn,
            "frame": {
                "active_topic_id": frame.active_topic_id,
                "thread_message_ids": list(frame.thread_message_ids),
                "parts": [part.to_dict() for part in frame.parts],
            },
            "thread": [
                {
                    "info_id": message.sys.info_id,
                    "role": message.role,
                    "origin": message.origin,
                    "content": message.content,
                }
                for message in composer.thread(session)
            ],
            "state": state.to_dict() if state else None,
        }
    finally:
        application.stop()


def dump_session_topic_context(
    workspace: Path,
    session_id: str,
    destination: Path,
) -> Path:
    """Write the session's topic frame and stored graph as JSON."""

    return _write_json(
        destination, build_session_topic_context(workspace, session_id)
    )


def dump_session_model_context(
    workspace: Path,
    session_id: str,
    destination: Path,
) -> Path:
    """Write the provider-facing request payloads for all agents as JSON."""

    return _write_json(
        destination, build_session_model_payloads(workspace, session_id)
    )


def _write_json(destination: Path, payload: Any) -> Path:
    """Write one formatted JSON dump, creating parent directories as needed."""

    resolved_destination = destination.expanduser().resolve()
    resolved_destination.parent.mkdir(parents=True, exist_ok=True)
    resolved_destination.write_text(
        json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    return resolved_destination
