"""Core domain records for the aiix prototype."""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from typing import Any

from aiix.domain.inference import InformationMetadata
from aiix.domain.context_graph import (
    ContextGraph,
    tool_call_message_ids,
    validate_transcript_references,
)

SESSION_SCHEMA_VERSION = 12

# Session-lifetime hosts: exactly one per session. Asking for one by kind returns the
# session's own, creating it if the session has none yet.
#
# Only `agent` qualifies. A session scopes agent runtimes and nothing else (`D7`), so a
# tool runtime is not a session host -- there is one per *orchestrator*, shared by every
# session, and it is reached as a capability rather than as a session's own.
SESSION_HOST_RUNTIME_KINDS = frozenset({"agent"})

# Kinds a session scopes. `subagent` is an agent, so a session scopes it too; it is
# per-request rather than session-lifetime, which is a different axis.
SESSION_SCOPED_RUNTIME_KINDS = frozenset({"agent", "subagent"})

# Per-request runtimes: a fresh one for every piece of work, and one-shot. Asking for
# one by kind must *mint* it — returning an existing instance would hand new work to a
# runtime already carrying someone else's. Cardinality is a property of the kind, not
# a convention each caller has to remember (refactor.md G5/G6).
PER_REQUEST_RUNTIME_KINDS = frozenset({"subagent"})

# Orchestrator-owned: one per orchestrator, shared by every session, owned by nothing
# smaller (`D7`). Reached as a capability through `get_any_port(kind)`, never named, so
# no caller has to know there is only one.
ORCHESTRATOR_RUNTIME_KINDS = frozenset({"shell_execution", "internet_access"})

RUNTIME_KINDS = set(
    SESSION_HOST_RUNTIME_KINDS
    | PER_REQUEST_RUNTIME_KINDS
    | ORCHESTRATOR_RUNTIME_KINDS
)

MODULE_RUNTIME_KIND_PATTERN = re.compile(
    r"^module\.[a-z][a-z0-9_]*\.[a-z][a-z0-9_]*$"
)

# A runtime status describes the *runtime*. How its work turned out is carried by the
# request's final response, which is why there is no succeeded/failed/cancelled here.
#
# - `idle`: ready, with no work running.
# - `active`: handling work, including while that work unwinds after a cancel.
# - `error`: still registered but broken (its worker vanished without retiring its
#   operation). It refuses new work until it is stopped.
# - `lost`: gone. It can no longer be reached or run anything. This is the only
#   terminal status.
RUNTIME_STATUSES = {"idle", "active", "error", "lost"}
RUNTIME_TERMINAL_STATUSES = frozenset({"lost"})

# Why a runtime became `lost`, when the orchestrator knows. It never changes the
# runtime's own status; it only lets the orchestrator's status summary say more than
# `lost`. Unset means nobody accounted for the end: a crash, or a record that startup
# recovery found orphaned by a previous process.
#
# - `terminated`: the orchestrator asked it to stop (cancel, session stop, shutdown).
# - `finished`: a one-shot runtime completed its work and closed.
RUNTIME_END_REASONS = frozenset({"terminated", "finished"})

# Records written before the four-status model. Read-time only: every write uses the
# current vocabulary, so a legacy record is rewritten the next time it is saved.
_LEGACY_RUNTIME_STATUSES: dict[str, tuple[str, str | None]] = {
    "starting": ("idle", None),
    "running": ("active", None),
    "terminating": ("active", None),
    "terminated": ("lost", "terminated"),
}


def runtime_summary_status(status: str, end_reason: str | None) -> str:
    """Return the status the orchestrator summary shows for one runtime.

    Live statuses pass through. A `lost` runtime shows why it ended when that is
    known, so a stopped or completed runtime is not reported as if it vanished.
    """

    if status in RUNTIME_TERMINAL_STATUSES and end_reason in RUNTIME_END_REASONS:
        return end_reason
    return status


@dataclass(slots=True)
class RuntimeRecord:
    """Persist the minimal lifecycle identity of one runtime object."""

    runtime_id: str
    runtime_kind: str
    # `None` for a runtime no session owns. A session scopes agent runtimes only
    # (`D7`), so the orchestrator's shared tool runtime has no session, and the work it
    # runs carries its own session per operation.
    session_id: str | None
    parent_runtime_id: str | None
    signature: str | None
    status: str
    created_at: str
    updated_at: str
    # Who called `create_runtime`. Distinct from `parent_runtime_id`, which means "the
    # runtime this work reports to" and is deliberately re-pointed once the reporter is
    # known -- a subagent is created by a tool runtime and then re-parented to the
    # agent waiting on it. One field cannot carry both: addressing needs the creator
    # (a capability it was handed), reporting needs the reporter.
    created_by_runtime_id: str | None = None
    # Set together with the transition to `lost`; see `RUNTIME_END_REASONS`.
    end_reason: str | None = None

    def __post_init__(self) -> None:
        """Reject unsupported kinds and lifecycle states at the domain boundary."""

        if (
            self.runtime_kind not in RUNTIME_KINDS
            and not MODULE_RUNTIME_KIND_PATTERN.fullmatch(self.runtime_kind)
        ):
            raise ValueError(f"Unsupported runtime kind: {self.runtime_kind}")
        if self.status not in RUNTIME_STATUSES:
            raise ValueError(f"Unsupported runtime status: {self.status}")
        if self.end_reason is not None and self.end_reason not in RUNTIME_END_REASONS:
            raise ValueError(f"Unsupported runtime end reason: {self.end_reason}")

    @property
    def summary_status(self) -> str:
        """Return the orchestrator-summary status for this record."""

        return runtime_summary_status(self.status, self.end_reason)

    def to_dict(self) -> dict[str, Any]:
        """Convert the lifecycle record into a serializable dictionary."""

        return asdict(self)

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "RuntimeRecord":
        """Build a lifecycle record from stored JSON."""

        status = str(payload["status"])
        end_reason = (
            str(payload["end_reason"]) if payload.get("end_reason") is not None else None
        )
        if status in _LEGACY_RUNTIME_STATUSES:
            status, legacy_reason = _LEGACY_RUNTIME_STATUSES[status]
            end_reason = end_reason or legacy_reason
        return cls(
            runtime_id=str(payload["runtime_id"]),
            runtime_kind=str(payload["runtime_kind"]),
            session_id=(
                str(payload["session_id"])
                if payload.get("session_id") is not None
                else None
            ),
            parent_runtime_id=(
                str(payload["parent_runtime_id"])
                if payload.get("parent_runtime_id") is not None
                else None
            ),
            # Absent in records written before this field existed. Those runtimes are
            # being reconciled, not addressed, so an unknown creator is harmless.
            created_by_runtime_id=(
                str(payload["created_by_runtime_id"])
                if payload.get("created_by_runtime_id") is not None
                else None
            ),
            signature=(
                str(payload["signature"])
                if payload.get("signature") is not None
                else None
            ),
            status=status,
            created_at=str(payload["created_at"]),
            updated_at=str(payload["updated_at"]),
            end_reason=end_reason,
        )


@dataclass(slots=True)
class CommandToolCallRecord:
    """Persist one interface-originated direct tool call in its session."""

    command_call_id: str
    source_runtime_id: str
    tool_name: str
    arguments: dict[str, Any]
    status: str
    requested_at: str
    completed_at: str | None = None
    result: dict[str, Any] | None = None
    spawned_runtime_ids: list[str] = field(default_factory=list)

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
        raw_spawned = payload.get("spawned_runtime_ids", []) or []
        if not isinstance(raw_spawned, list):
            raise ValueError("spawned_runtime_ids must be an array.")
        return cls(
            command_call_id=str(payload["command_call_id"]),
            source_runtime_id=str(payload["source_runtime_id"]),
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
            spawned_runtime_ids=[str(runtime_id) for runtime_id in raw_spawned],
        )


@dataclass(slots=True)
class AgentRecord:
    """Represent one resolved agent inside a session.

    Runtime identity, workspace, and model-catalog properties are populated by the
    session service. They remain available to runtime consumers but are deliberately
    omitted from the nested durable record when they can be recovered from the
    surrounding session or current model catalog.
    """

    runtime_id: str
    agent_area: str
    workspace: str
    model: str
    adapter_type: str
    credential_name: str
    created_at: str
    updated_at: str
    appended_message: str | None = None
    parent_runtime_id: str | None = None
    task_name: str | None = None
    config: dict[str, Any] = field(default_factory=dict)
    metadata: dict[str, Any] = field(default_factory=dict)
    messages: list["MessageRecord"] = field(default_factory=list)
    # The agent's context graph: an index over `messages`, never a copy of them.
    # Absent until the agent's engine seeds it (today: the topic context engine's
    # main agent).
    context_graph: ContextGraph | None = None
    # A child agent's own workspace, when its module area gave it one; `workspace`
    # then holds this instead of the session's. Persisted only when set.
    workspace_override: str | None = None

    def to_dict(self, *, is_main: bool = False) -> dict[str, Any]:
        """Convert the record into its compact nested session representation."""

        payload: dict[str, Any] = {
            "model": self.model,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "config": dict(self.config),
            "metadata": dict(self.metadata),
            "messages": [message.to_dict() for message in self.messages],
        }
        if not is_main:
            payload["area"] = self.agent_area
        if self.appended_message is not None:
            payload["appended_message"] = self.appended_message
        if self.parent_runtime_id is not None:
            payload["parent_runtime_id"] = self.parent_runtime_id
        if self.task_name is not None:
            payload["task_name"] = self.task_name
        if self.context_graph is not None:
            payload["context_graph"] = self.context_graph.to_dict()
        if not is_main and self.workspace_override:
            payload["workspace"] = self.workspace_override
        return payload

    @classmethod
    def from_dict(
        cls,
        payload: dict[str, Any],
        *,
        runtime_id: str,
        workspace: str,
        is_main: bool,
    ) -> "AgentRecord":
        """Build an unresolved in-memory agent from compact stored JSON data."""

        config = dict(payload.get("config", {}))
        raw_graph = payload.get("context_graph")
        if raw_graph is not None and not isinstance(raw_graph, dict):
            raise ValueError("An agent context_graph must be an object or absent.")
        messages = [
            MessageRecord.from_dict(item) for item in payload.get("messages", []) or []
        ]
        context_graph = None
        if isinstance(raw_graph, dict):
            context_graph = ContextGraph.from_dict(raw_graph)
            # One-way upgrade of pre-module folds. Never import a provider on load.
            for node in context_graph.topics():
                old = raw_graph["nodes"][node.node_id].get("payload") or {}
                candidates = old.get("candidate_memories")
                if isinstance(candidates, list) and candidates:
                    owned = node.attachments.modules.setdefault("memory", {"version": 1})
                    owned.setdefault("fold:legacy", {"candidate_memories": candidates})
            # Graph references are views over *this* agent's transcript; one that
            # names a message it does not hold is corruption, not repairable drift.
            validate_transcript_references(
                context_graph,
                [message.sys.info_id for message in messages],
                tool_call_message_ids(messages),
            )
        raw_area = payload.get("area", payload.get("profile"))
        if is_main:
            if raw_area is not None:
                raise ValueError("The main agent cannot declare a child area.")
            agent_area = str(
                config.get("agent_area", config.get("agent_category", ""))
            ).strip()
        else:
            agent_area = str(raw_area or "").strip()
            if not agent_area:
                raise ValueError("Every child agent must declare an area.")
        raw_override = payload.get("workspace")
        if raw_override is not None and (
            is_main or not isinstance(raw_override, str) or not raw_override.strip()
        ):
            raise ValueError(
                "Only a child agent may declare its own workspace, as a non-empty string."
            )
        workspace_override = raw_override.strip() if raw_override else None

        return cls(
            runtime_id=runtime_id,
            agent_area=agent_area,
            workspace=workspace_override or workspace,
            model=str(payload["model"]),
            adapter_type="",
            credential_name="",
            created_at=str(payload["created_at"]),
            updated_at=str(payload["updated_at"]),
            appended_message=(
                str(payload["appended_message"])
                if payload.get("appended_message") is not None
                else None
            ),
            parent_runtime_id=(
                str(payload["parent_runtime_id"])
                if payload.get("parent_runtime_id") is not None
                else None
            ),
            task_name=(
                str(payload["task_name"])
                if payload.get("task_name") is not None
                else None
            ),
            config=config,
            metadata=dict(payload.get("metadata", {})),
            messages=messages,
            context_graph=context_graph,
            workspace_override=workspace_override,
        )


@dataclass(slots=True)
class SessionRecord:
    """Represent one backend session/topic.

    A session owns multiple independently configured agents. Each agent contains
    its own transcript, while the session owns only shared
    conversation metadata and lifecycle state.
    """

    session_id: str
    title: str
    status: str
    workspace: str
    updated_at: str
    main_runtime_id: str
    runtime_ids: list[str] = field(default_factory=list)
    agents: dict[str, AgentRecord] = field(default_factory=dict)
    command_tool_calls: list[CommandToolCallRecord] = field(default_factory=list)
    # Present only for sessions running the topic context engine. Topic structure is
    # the *internal* shape of the main conversation, so it is absent for the linear
    # default and never spans sessions.
    session_metadata: dict[str, Any] = field(default_factory=dict)
    recovery_payload: dict[str, Any] = field(default_factory=dict)
    schema_version: int = SESSION_SCHEMA_VERSION

    def main_context_graph(self) -> ContextGraph | None:
        """Return the main agent's context graph, if it has one."""

        main = self.agents.get(self.main_runtime_id)
        return main.context_graph if main is not None else None

    def to_dict(self) -> dict[str, Any]:
        """Convert the record into a plain serializable dictionary."""

        return {
            "schema_version": self.schema_version,
            "session_id": self.session_id,
            "title": self.title,
            "status": self.status,
            "workspace": self.workspace,
            "updated_at": self.updated_at,
            "main_runtime_id": self.main_runtime_id,
            "runtime_ids": list(self.runtime_ids),
            "agents": {
                runtime_id: agent.to_dict(is_main=runtime_id == self.main_runtime_id)
                for runtime_id, agent in self.agents.items()
            },
            "command_tool_calls": [
                command_call.to_dict() for command_call in self.command_tool_calls
            ],
            "session_metadata": dict(self.session_metadata),
            "recovery_payload": dict(self.recovery_payload),
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "SessionRecord":
        """Build a session record from stored JSON data."""

        schema_version = int(payload.get("schema_version", 0))
        if schema_version != SESSION_SCHEMA_VERSION:
            raise ValueError(
                f"Unsupported session schema version: {schema_version}; "
                f"expected {SESSION_SCHEMA_VERSION}."
            )
        main_runtime_id = str(payload["main_runtime_id"])
        workspace = str(payload["workspace"]).strip()
        if not workspace:
            raise ValueError("Session workspace must be a non-empty string.")
        raw_agents = payload.get("agents")
        if not isinstance(raw_agents, dict) or not raw_agents:
            raise ValueError("Session agents must be a non-empty object.")
        if any(not isinstance(item, dict) for item in raw_agents.values()):
            raise ValueError("Every session agent must be an object.")
        agents = {
            str(runtime_id): AgentRecord.from_dict(
                item,
                runtime_id=str(runtime_id),
                workspace=workspace,
                is_main=str(runtime_id) == main_runtime_id,
            )
            for runtime_id, item in raw_agents.items()
        }
        if main_runtime_id not in agents:
            raise ValueError(f"Session main runtime does not own an agent: {main_runtime_id}")
        if agents[main_runtime_id].parent_runtime_id is not None:
            raise ValueError("The main agent cannot have a parent_runtime_id.")
        missing_parents = {
            agent.parent_runtime_id
            for agent in agents.values()
            if agent.parent_runtime_id is not None
            and agent.parent_runtime_id not in agents
        }
        if missing_parents:
            raise ValueError(
                "Session agents reference missing parents: "
                + ", ".join(sorted(missing_parents))
            )
        for runtime_id in agents:
            seen: set[str] = set()
            current_id: str | None = runtime_id
            while current_id is not None:
                if current_id in seen:
                    raise ValueError(
                        f"Session agent parent cycle detected at: {current_id}"
                    )
                seen.add(current_id)
                current_id = agents[current_id].parent_runtime_id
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
        if any(call.source_runtime_id not in agents for call in command_tool_calls):
            raise ValueError("Command tool calls must reference existing agent runtimes.")
        if any(
            spawned_runtime_id not in agents
            for call in command_tool_calls
            for spawned_runtime_id in call.spawned_runtime_ids
        ):
            raise ValueError("Command tool calls reference missing spawned runtimes.")
        raw_runtime_ids = payload.get("runtime_ids", []) or []
        if not isinstance(raw_runtime_ids, list):
            raise ValueError("Session runtime_ids must be an array.")
        runtime_ids = [str(runtime_id) for runtime_id in raw_runtime_ids]
        if len(runtime_ids) != len(set(runtime_ids)):
            raise ValueError("Session runtime IDs must be unique.")
        if main_runtime_id not in runtime_ids:
            runtime_ids.append(main_runtime_id)
        missing_runtime_refs = set(agents) - set(runtime_ids)
        if missing_runtime_refs:
            raise ValueError(
                "Session agents are missing runtime references: "
                + ", ".join(sorted(missing_runtime_refs))
            )

        return cls(
            session_id=str(payload["session_id"]),
            title=str(payload["title"]),
            status=str(payload["status"]),
            workspace=workspace,
            updated_at=str(payload["updated_at"]),
            main_runtime_id=main_runtime_id,
            runtime_ids=runtime_ids,
            agents=agents,
            command_tool_calls=command_tool_calls,
            session_metadata=dict(payload.get("session_metadata", {})),
            recovery_payload=dict(payload.get("recovery_payload", {})),
            schema_version=SESSION_SCHEMA_VERSION,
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
    origin: str = "user"
    kind: str = "message"
    name: str | None = None
    tool_calls: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        """Convert the record into a plain serializable dictionary."""

        return asdict(self)

    def __post_init__(self) -> None:
        if self.role not in {"system", "user", "agent"}:
            raise ValueError(f"Unsupported message role: {self.role}")
        if self.kind not in {"message", "tool_result"}:
            raise ValueError(f"Unsupported message kind: {self.kind}")
        if self.kind == "tool_result" and self.role != "user":
            raise ValueError("Tool-result messages must use the user role.")
        if not self.origin.strip():
            raise ValueError("Message origin must not be empty.")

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
            origin=str(payload["origin"]),
            kind=str(payload["kind"]),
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
