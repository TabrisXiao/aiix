"""Core domain records for the aiix prototype."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any

from aiix.domain.inference import InformationMetadata

MAIN_AGENT_ID = "agent_main"
SESSION_SCHEMA_VERSION = 4


@dataclass(slots=True)
class CommandToolCallRecord:
    """Persist one interface-originated direct tool call in its session."""

    command_call_id: str
    agent_id: str
    tool_name: str
    arguments: dict[str, Any]
    status: str
    requested_at: str
    completed_at: str | None = None
    result: dict[str, Any] | None = None
    spawned_agent_ids: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        """Convert the record into a plain serializable dictionary."""

        return asdict(self)

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "CommandToolCallRecord":
        """Build a direct tool-call record from stored JSON data."""

        status = str(payload["status"])
        if status not in {"running", "completed", "failed", "interrupted"}:
            raise ValueError(f"Unsupported command tool-call status: {status}")
        raw_result = payload.get("result")
        if raw_result is not None and not isinstance(raw_result, dict):
            raise ValueError("Command tool-call result must be an object or null.")
        raw_spawned = payload.get("spawned_agent_ids", []) or []
        if not isinstance(raw_spawned, list):
            raise ValueError("spawned_agent_ids must be an array.")
        return cls(
            command_call_id=str(payload["command_call_id"]),
            agent_id=str(payload["agent_id"]),
            tool_name=str(payload["tool_name"]),
            arguments=dict(payload.get("arguments", {})),
            status=status,
            requested_at=str(payload["requested_at"]),
            completed_at=(
                str(payload["completed_at"])
                if payload.get("completed_at") is not None
                else None
            ),
            result=dict(raw_result) if isinstance(raw_result, dict) else None,
            spawned_agent_ids=[str(agent_id) for agent_id in raw_spawned],
        )


@dataclass(slots=True)
class AgentRecord:
    """Represent one independently configured agent inside a session."""

    agent_id: str
    agent_type: str
    workspace: str
    model: str
    adapter_type: str
    credential_name: str
    created_at: str
    updated_at: str
    appended_message: str | None = None
    parent_agent_id: str | None = None
    task_name: str | None = None
    config: dict[str, Any] = field(default_factory=dict)
    metadata: dict[str, Any] = field(default_factory=dict)
    messages: list["MessageRecord"] = field(default_factory=list)
    runs: list["RunRecord"] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        """Convert the record into a plain serializable dictionary."""

        return asdict(self)

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "AgentRecord":
        """Build an agent record from stored JSON data."""

        return cls(
            agent_id=str(payload["agent_id"]),
            agent_type=str(payload["agent_type"]),
            workspace=str(payload["workspace"]),
            model=str(payload["model"]),
            adapter_type=str(payload["adapter_type"]),
            credential_name=str(payload["credential_name"]),
            created_at=str(payload["created_at"]),
            updated_at=str(payload["updated_at"]),
            appended_message=(
                str(payload["appended_message"])
                if payload.get("appended_message") is not None
                else None
            ),
            parent_agent_id=(
                str(payload["parent_agent_id"])
                if payload.get("parent_agent_id") is not None
                else None
            ),
            task_name=(
                str(payload["task_name"])
                if payload.get("task_name") is not None
                else None
            ),
            config=dict(payload.get("config", {})),
            metadata=dict(payload.get("metadata", {})),
            messages=[
                MessageRecord.from_dict(item)
                for item in payload.get("messages", []) or []
            ],
            runs=[RunRecord.from_dict(item) for item in payload.get("runs", []) or []],
        )


@dataclass(slots=True)
class SessionRecord:
    """Represent one backend session/topic.

    A session owns multiple independently configured agents. Each agent contains
    its own transcript and run history, while the session owns only shared
    conversation metadata and lifecycle state.
    """

    session_id: str
    title: str
    status: str
    updated_at: str
    main_agent_id: str = MAIN_AGENT_ID
    agents: dict[str, AgentRecord] = field(default_factory=dict)
    command_tool_calls: list[CommandToolCallRecord] = field(default_factory=list)
    session_metadata: dict[str, Any] = field(default_factory=dict)
    recovery_payload: dict[str, Any] = field(default_factory=dict)
    schema_version: int = SESSION_SCHEMA_VERSION

    def to_dict(self) -> dict[str, Any]:
        """Convert the record into a plain serializable dictionary."""

        return asdict(self)

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "SessionRecord":
        """Build a session record from stored JSON data."""

        schema_version = int(payload.get("schema_version", 0))
        if schema_version != SESSION_SCHEMA_VERSION:
            raise ValueError(
                f"Unsupported session schema version: {schema_version}; "
                f"expected {SESSION_SCHEMA_VERSION}."
            )
        main_agent_id = str(payload["main_agent_id"])
        raw_agents = payload.get("agents")
        if not isinstance(raw_agents, dict) or not raw_agents:
            raise ValueError("Session agents must be a non-empty object.")
        if any(not isinstance(item, dict) for item in raw_agents.values()):
            raise ValueError("Every session agent must be an object.")
        agents = {
            str(agent_id): AgentRecord.from_dict(item)
            for agent_id, item in raw_agents.items()
        }
        if main_agent_id not in agents:
            raise ValueError(f"Session main agent does not exist: {main_agent_id}")
        if any(key != agent.agent_id for key, agent in agents.items()):
            raise ValueError("Session agent keys must match their agent_id fields.")
        if agents[main_agent_id].parent_agent_id is not None:
            raise ValueError("The main agent cannot have a parent_agent_id.")
        missing_parents = {
            agent.parent_agent_id
            for agent in agents.values()
            if agent.parent_agent_id is not None
            and agent.parent_agent_id not in agents
        }
        if missing_parents:
            raise ValueError(
                "Session agents reference missing parents: "
                + ", ".join(sorted(missing_parents))
            )
        for agent_id in agents:
            seen: set[str] = set()
            current_id: str | None = agent_id
            while current_id is not None:
                if current_id in seen:
                    raise ValueError(
                        f"Session agent parent cycle detected at: {current_id}"
                    )
                seen.add(current_id)
                current_id = agents[current_id].parent_agent_id
        information_ids = [
            message.sys.info_id
            for agent in agents.values()
            for message in agent.messages
        ]
        information_ids.extend(
            str(tool_call["sys"]["info_id"])
            for agent in agents.values()
            for message in agent.messages
            for tool_call in message.tool_calls
        )
        if len(information_ids) != len(set(information_ids)):
            raise ValueError("Session information IDs must be unique.")
        raw_command_calls = payload.get("command_tool_calls", []) or []
        if not isinstance(raw_command_calls, list):
            raise ValueError("Session command_tool_calls must be an array.")
        command_tool_calls = [
            CommandToolCallRecord.from_dict(item)
            for item in raw_command_calls
            if isinstance(item, dict)
        ]
        if len(command_tool_calls) != len(raw_command_calls):
            raise ValueError("Every command tool-call record must be an object.")
        command_call_ids = [call.command_call_id for call in command_tool_calls]
        if len(command_call_ids) != len(set(command_call_ids)):
            raise ValueError("Session command tool-call IDs must be unique.")
        if any(call.agent_id not in agents for call in command_tool_calls):
            raise ValueError("Command tool calls must reference existing agents.")
        if any(
            spawned_agent_id not in agents
            for call in command_tool_calls
            for spawned_agent_id in call.spawned_agent_ids
        ):
            raise ValueError("Command tool calls reference missing spawned agents.")
        return cls(
            session_id=str(payload["session_id"]),
            title=str(payload["title"]),
            status=str(payload["status"]),
            updated_at=str(payload["updated_at"]),
            main_agent_id=main_agent_id,
            agents=agents,
            command_tool_calls=command_tool_calls,
            session_metadata=dict(payload.get("session_metadata", {})),
            recovery_payload=dict(payload.get("recovery_payload", {})),
            schema_version=schema_version,
        )


@dataclass(slots=True)
class RunRecord:
    """Represent one run inside a session."""

    run_id: str
    status: str
    started_at: str
    finished_at: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """Convert the record into a plain serializable dictionary."""

        return asdict(self)

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "RunRecord":
        """Build a run record from stored JSON data."""

        return cls(
            run_id=str(payload["run_id"]),
            status=str(payload["status"]),
            started_at=str(payload["started_at"]),
            finished_at=payload.get("finished_at"),
        )


@dataclass(slots=True)
class MessageRecord:
    """Represent one persisted model-facing conversation message.

    Tool-call fields are optional because ordinary user, assistant, and system
    messages do not need them. Structured fields let a resumed agent reconstruct
    the exact provider-facing assistant/tool turn.
    """

    sys: InformationMetadata
    role: str
    content: str
    created_at: str
    name: str | None = None
    tool_calls: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        """Convert the record into a plain serializable dictionary."""

        return asdict(self)

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "MessageRecord":
        """Build a message record from stored JSON data."""

        raw_tool_calls = payload.get("tool_calls", []) or []
        tool_calls: list[dict[str, Any]] = []
        for raw_tool_call in raw_tool_calls:
            if not isinstance(raw_tool_call, dict):
                raise ValueError("Persisted tool calls must be objects.")
            raw_sys = raw_tool_call.get("sys")
            if not isinstance(raw_sys, dict):
                raise ValueError("Persisted tool call requires a sys object.")
            metadata = InformationMetadata(
                info_id=str(raw_sys["info_id"]),
                parent_id=(
                    str(raw_sys["parent_id"])
                    if raw_sys.get("parent_id") is not None
                    else None
                ),
            )
            raw_arguments = raw_tool_call.get("arguments", {})
            tool_calls.append(
                {
                    "sys": metadata.to_dict(),
                    "name": str(raw_tool_call["name"]),
                    "arguments": (
                        dict(raw_arguments)
                        if isinstance(raw_arguments, dict)
                        else {}
                    ),
                }
            )
        return cls(
            sys=InformationMetadata(
                info_id=str(payload["sys"]["info_id"]),
                parent_id=(
                    str(payload["sys"]["parent_id"])
                    if payload["sys"].get("parent_id") is not None
                    else None
                ),
            ),
            role=str(payload["role"]),
            content=str(payload["content"]),
            created_at=str(payload["created_at"]),
            name=str(payload["name"]) if payload.get("name") is not None else None,
            tool_calls=tool_calls,
        )


@dataclass(slots=True)
class UserProfile:
    """Represent the single local user's saved preferences."""

    user_id: str
    preferences: dict[str, Any]
    updated_at: str

    def to_dict(self) -> dict[str, Any]:
        """Convert the record into a plain serializable dictionary."""

        return asdict(self)

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "UserProfile":
        """Build a user profile from stored JSON data."""

        return cls(
            user_id=str(payload["user_id"]),
            preferences=dict(payload.get("preferences", {})),
            updated_at=str(payload["updated_at"]),
        )


@dataclass(slots=True)
class MemoryRecord:
    """Represent a future memory entry placeholder."""

    memory_id: str
    scope: str
    session_id: str | None
    content: str
    updated_at: str

    def to_dict(self) -> dict[str, Any]:
        """Convert the record into a plain serializable dictionary."""

        return asdict(self)

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "MemoryRecord":
        """Build a memory record from stored JSON data."""

        return cls(
            memory_id=str(payload["memory_id"]),
            scope=str(payload["scope"]),
            session_id=payload.get("session_id"),
            content=str(payload["content"]),
            updated_at=str(payload["updated_at"]),
        )
