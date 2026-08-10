"""Session service for the aiix prototype."""

from __future__ import annotations

from uuid import uuid4

from aiix.config.session_config import SessionConfigManager
from aiix.domain.models import (
    MAIN_AGENT_ID,
    AgentRecord,
    CommandToolCallRecord,
    MessageRecord,
    SessionRecord,
)
from aiix.domain.inference import InformationMetadata
from aiix.domain.protocol import utc_now_iso
from aiix.runtime.runtime_environment import (
    collect_runtime_environment_info,
    format_runtime_environment_heads_up,
)
from aiix.storage.base import StorageProvider

_FIRST_CLASS_AGENT_CONFIG_KEYS = {"model", "adapter_type", "credential_name"}


class SessionNotFoundError(RuntimeError):
    """Raised when a requested session does not exist."""


class AgentNotFoundError(RuntimeError):
    """Raised when a requested agent does not exist inside a session."""


class SessionService:
    """Own session lifecycle rules for the backend.

    The service is intentionally small. It handles only session records and
    session-owned message persistence so the prototype can evolve gradually.
    """

    def __init__(
        self,
        storage: StorageProvider,
        config_manager: SessionConfigManager,
        workspace: str = "",
    ) -> None:
        """Store the dependencies used by the service."""

        self._storage = storage
        self._config_manager = config_manager
        self._workspace = workspace
        self._recover_interrupted_command_tool_calls()

    def create_session(
        self,
        title: str,
        session_id: str | None = None,
        session_config: dict[str, object] | None = None,
        workspace: str | None = None,
    ) -> SessionRecord:
        """Create and persist a new session record.

        Keeping ID and timestamp creation here makes session defaults consistent
        across the backend.
        """

        timestamp = utc_now_iso()
        resolved_config = self._config_manager.resolve_config(session_config)
        main_agent = self._build_agent_record(
            agent_id=MAIN_AGENT_ID,
            agent_type="main",
            agent_config=resolved_config,
            parent_agent_id=None,
            task_name=None,
            appended_message=None,
            timestamp=timestamp,
            workspace=workspace,
        )
        session = SessionRecord(
            session_id=session_id or f"sess_{uuid4().hex[:12]}",
            title=title,
            status="active",
            updated_at=timestamp,
            main_agent_id=main_agent.agent_id,
            agents={main_agent.agent_id: main_agent},
            session_metadata={},
            recovery_payload={},
        )
        self._storage.sessions.save(session)
        self._save_agent_start_heads_up(session.session_id, main_agent.agent_id)
        return self.get_session(session.session_id)

    def get_session(self, session_id: str) -> SessionRecord:
        """Load one session or raise a clear domain error."""

        session = self._storage.sessions.load(session_id)
        if session is None:
            raise SessionNotFoundError(f"Unknown session: {session_id}")
        return session

    def create_agent(
        self,
        session_id: str,
        *,
        agent_type: str,
        agent_config: dict[str, object] | None = None,
        parent_agent_id: str | None = None,
        task_name: str | None = None,
        workspace: str | None = None,
        model: str | None = None,
        adapter_type: str | None = None,
        credential_name: str | None = None,
        appended_message: str | None = None,
        agent_id: str | None = None,
        metadata: dict[str, object] | None = None,
    ) -> AgentRecord:
        """Create one independently configured agent inside an existing session."""

        session = self.get_session(session_id)
        if parent_agent_id is not None:
            parent_agent = self._find_agent(session, parent_agent_id)
            if workspace is None:
                workspace = parent_agent.workspace
        config_override = dict(agent_config or {})
        if model is not None:
            config_override["model"] = model
        resolved_config = self._config_manager.resolve_config(config_override)
        timestamp = utc_now_iso()
        agent = self._build_agent_record(
            agent_id=agent_id or f"agent_{uuid4().hex[:12]}",
            agent_type=agent_type,
            agent_config=resolved_config,
            parent_agent_id=parent_agent_id,
            task_name=task_name,
            appended_message=appended_message,
            timestamp=timestamp,
            metadata=metadata,
            workspace=workspace,
        )
        explicit_properties = {
            "workspace": workspace,
            "model": model,
            "adapter_type": adapter_type,
            "credential_name": credential_name,
        }
        self._apply_explicit_agent_properties(agent, explicit_properties)
        if agent.agent_id in session.agents:
            raise ValueError(f"Agent already exists in session: {agent.agent_id}")
        session.agents[agent.agent_id] = agent
        session.updated_at = timestamp
        self._storage.sessions.save(session)
        self._save_agent_start_heads_up(session_id, agent.agent_id)
        return self.get_agent(session_id, agent.agent_id)

    def get_agent(self, session_id: str, agent_id: str | None = None) -> AgentRecord:
        """Return one agent from a session, defaulting to its main agent."""

        session = self.get_session(session_id)
        return self._find_agent(session, agent_id or session.main_agent_id)

    def list_agents(self, session_id: str) -> list[AgentRecord]:
        """Return all agents contained by one session."""

        return list(self.get_session(session_id).agents.values())

    def get_agent_config(
        self,
        session_id: str,
        agent_id: str | None = None,
    ) -> dict[str, object]:
        """Return the independently persisted config for one session agent."""

        return self._effective_agent_config(self.get_agent(session_id, agent_id))

    def update_agent_config(
        self,
        session_id: str,
        agent_id: str,
        agent_config: dict[str, object] | None = None,
        *,
        properties: dict[str, object] | None = None,
    ) -> AgentRecord:
        """Update one agent's runtime config and first-class properties."""

        session = self.get_session(session_id)
        agent = self._find_agent(session, agent_id)
        provided = properties or {}
        config_override = dict(agent_config or {})
        if "model" in provided:
            config_override["model"] = provided["model"]
        resolved_config = self._config_manager.resolve_config(
            override=config_override,
            base_config=self._effective_agent_config(agent),
        )
        self._apply_agent_config(agent, resolved_config)
        if "workspace" in provided:
            workspace = str(provided["workspace"]).strip()
            if not workspace:
                raise ValueError("Agent workspace must be a non-empty string.")
            agent.workspace = workspace
        if "model" in provided:
            model = str(provided["model"]).strip()
            if not model:
                raise ValueError("Agent model must be a non-empty string.")
            agent.model = model
        if "adapter_type" in provided:
            adapter_type = str(provided["adapter_type"]).strip().lower()
            if not adapter_type:
                raise ValueError("Agent adapter_type must be a non-empty string.")
            agent.adapter_type = adapter_type
        if "credential_name" in provided:
            credential_name = str(provided["credential_name"]).strip()
            if not credential_name:
                raise ValueError("Agent credential_name must be a non-empty string.")
            agent.credential_name = credential_name
        if "appended_message" in provided:
            appended_message = provided["appended_message"]
            agent.appended_message = (
                str(appended_message).strip()
                if isinstance(appended_message, str) and appended_message.strip()
                else None
            )
        agent.updated_at = utc_now_iso()
        session.updated_at = agent.updated_at
        self._storage.sessions.save(session)
        return agent

    def update_agent_metadata(
        self,
        session_id: str,
        agent_id: str,
        metadata: dict[str, object],
        *,
        merge: bool = True,
    ) -> AgentRecord:
        """Persist status and accounting metadata for one agent."""

        session = self.get_session(session_id)
        agent = self._find_agent(session, agent_id)
        if merge:
            updated = dict(agent.metadata)
            updated.update(metadata)
            agent.metadata = updated
        else:
            agent.metadata = dict(metadata)
        agent.updated_at = utc_now_iso()
        session.updated_at = agent.updated_at
        if agent_id == session.main_agent_id:
            session.session_metadata = dict(agent.metadata)
        self._storage.sessions.save(session)
        return agent

    def start_command_tool_call(
        self,
        session_id: str,
        *,
        agent_id: str,
        tool_name: str,
        arguments: dict[str, object],
        command_call_id: str | None = None,
    ) -> CommandToolCallRecord:
        """Persist a running interface-originated direct tool call."""

        session = self.get_session(session_id)
        self._find_agent(session, agent_id)
        resolved_tool_name = tool_name.strip()
        if not resolved_tool_name:
            raise ValueError("Command tool-call name must not be empty.")
        record = CommandToolCallRecord(
            command_call_id=command_call_id or f"cmdtool_{uuid4().hex[:12]}",
            agent_id=agent_id,
            tool_name=resolved_tool_name,
            arguments=dict(arguments),
            status="running",
            requested_at=utc_now_iso(),
        )
        if any(
            existing.command_call_id == record.command_call_id
            for existing in session.command_tool_calls
        ):
            raise ValueError(
                f"Command tool-call ID already exists: {record.command_call_id}"
            )
        session.command_tool_calls.append(record)
        session.updated_at = record.requested_at
        self._storage.sessions.save(session)
        return record

    def finish_command_tool_call(
        self,
        session_id: str,
        command_call_id: str,
        *,
        result: dict[str, object],
        spawned_agent_ids: list[str] | None = None,
    ) -> CommandToolCallRecord:
        """Complete one durable direct tool-call record."""

        session = self.get_session(session_id)
        record = next(
            (
                candidate
                for candidate in session.command_tool_calls
                if candidate.command_call_id == command_call_id
            ),
            None,
        )
        if record is None:
            raise ValueError(f"Unknown command tool call: {command_call_id}")
        if record.status != "running":
            raise ValueError(
                f"Command tool call is already terminal: {command_call_id}"
            )
        resolved_spawned_ids = list(spawned_agent_ids or [])
        missing_agents = [
            agent_id
            for agent_id in resolved_spawned_ids
            if agent_id not in session.agents
        ]
        if missing_agents:
            raise ValueError(
                "Command tool call references missing spawned agents: "
                + ", ".join(missing_agents)
            )
        record.result = dict(result)
        record.spawned_agent_ids = resolved_spawned_ids
        record.status = "completed" if bool(result.get("success")) else "failed"
        record.completed_at = utc_now_iso()
        session.updated_at = record.completed_at
        self._storage.sessions.save(session)
        return record

    def list_command_tool_calls(
        self,
        session_id: str,
    ) -> list[CommandToolCallRecord]:
        """Return the ordered direct tool-call history for one session."""

        return list(self.get_session(session_id).command_tool_calls)

    def list_sessions(self) -> list[SessionRecord]:
        """Return stored sessions for history or debugging views."""

        return self._storage.sessions.list_all()

    def touch_session(self, session_id: str, status: str | None = None) -> SessionRecord:
        """Update a session timestamp and optionally adjust its status."""

        session = self.get_session(session_id)
        session.updated_at = utc_now_iso()
        if status is not None:
            session.status = status
        self._storage.sessions.save(session)
        return session

    def update_session_config(
        self,
        session_id: str,
        session_config: dict[str, object] | None,
    ) -> SessionRecord:
        """Merge new config values into one session's stored config.

        This path lets the UI update session settings later without rebuilding
        the whole session record from scratch.
        """

        session = self.get_session(session_id)
        main_agent = self._find_agent(session, session.main_agent_id)
        resolved_config = self._config_manager.resolve_config(
            override=session_config,
            base_config=self._effective_agent_config(main_agent),
        )
        self._apply_agent_config(main_agent, resolved_config)
        session.updated_at = utc_now_iso()
        self._storage.sessions.save(session)
        return session

    def update_session_title(self, session_id: str, title: str) -> SessionRecord:
        """Update the stored title for one session."""

        session = self.get_session(session_id)
        session.title = title
        session.updated_at = utc_now_iso()
        self._storage.sessions.save(session)
        return session

    def apply_triage_result(
        self,
        session_id: str,
        title: str,
        triage_config: dict[str, object],
    ) -> SessionRecord:
        """Apply triage-selected title and config fields to one session.

        Triage chooses the working agent profile for a new session. Persisting
        both the title and the category/instruction config here keeps the
        session stable for later turns until a future explicit agent change.
        """

        session = self.get_session(session_id)
        session.title = title
        main_agent = self._find_agent(session, session.main_agent_id)
        resolved_config = self._config_manager.resolve_config(
            override=triage_config,
            base_config=self._effective_agent_config(main_agent),
        )
        self._apply_agent_config(main_agent, resolved_config)
        session.updated_at = utc_now_iso()
        self._storage.sessions.save(session)
        return session

    def get_session_config(self, session_id: str) -> dict[str, object]:
        """Return the resolved persisted config for one session."""

        session = self.get_session(session_id)
        return self._effective_agent_config(
            self._find_agent(session, session.main_agent_id)
        )

    def update_recovery_payload(self, session_id: str, payload: dict[str, object]) -> SessionRecord:
        """Replace the stored recovery payload for one session."""

        session = self.get_session(session_id)
        session.recovery_payload = dict(payload)
        session.updated_at = utc_now_iso()
        self._storage.sessions.save(session)
        return session

    def get_session_metadata(self, session_id: str) -> dict[str, object]:
        """Return the stored session metadata for one session."""

        session = self.get_session(session_id)
        return dict(session.session_metadata)

    def update_session_metadata(
        self,
        session_id: str,
        metadata: dict[str, object],
        *,
        merge: bool = True,
    ) -> SessionRecord:
        """Persist session metadata used by runtime and UI status views.

        The metadata is intentionally flexible so the prototype can add richer
        session state later without rewriting the whole session record shape.
        """

        session = self.get_session(session_id)
        if merge:
            updated_metadata = dict(session.session_metadata)
            updated_metadata.update(metadata)
            session.session_metadata = updated_metadata
        else:
            session.session_metadata = dict(metadata)
        session.updated_at = utc_now_iso()
        self._storage.sessions.save(session)
        return session

    def save_message(
        self,
        session_id: str,
        role: str,
        content: str,
        info_id: str | None = None,
        *,
        parent_id: str | None = None,
        name: str | None = None,
        tool_calls: list[dict[str, object]] | None = None,
        agent_id: str | None = None,
    ) -> MessageRecord:
        """Create and persist one message for a session.

        Message persistence lives here for now because the prototype does not
        yet have a dedicated conversation service implementation.
        """

        return self.save_messages(
            session_id,
            [
                {
                    "role": role,
                    "content": content,
                    "info_id": info_id,
                    "parent_id": parent_id,
                    "name": name,
                    "tool_calls": list(tool_calls or []),
                    "agent_id": agent_id,
                }
            ],
        )[0]

    def save_messages(
        self,
        session_id: str,
        messages: list[dict[str, object]],
        agent_id: str | None = None,
    ) -> list[MessageRecord]:
        """Persist an ordered batch of model-facing messages in one session write.

        A model may request multiple tools in one assistant response. Saving the
        assistant request and all corresponding tool results together prevents a
        resumed session from observing a partially persisted provider turn.
        """

        session = self.get_session(session_id)
        default_agent_id = agent_id or session.main_agent_id
        self._find_agent(session, default_agent_id)
        known_info_ids = self._collect_information_ids(session)
        records: list[MessageRecord] = []
        for payload in messages:
            raw_tool_calls = payload.get("tool_calls", [])
            tool_calls = (
                [
                    dict(tool_call)
                    for tool_call in raw_tool_calls
                    if isinstance(tool_call, dict)
                ]
                if isinstance(raw_tool_calls, list)
                else []
            )
            raw_info_id = payload.get("info_id")
            raw_parent_id = payload.get("parent_id")
            raw_name = payload.get("name")
            raw_agent_id = payload.get("agent_id")
            resolved_agent_id = (
                str(raw_agent_id)
                if isinstance(raw_agent_id, str) and raw_agent_id
                else default_agent_id
            )
            resolved_agent = self._find_agent(session, resolved_agent_id)
            resolved_info_id = (
                str(raw_info_id)
                if isinstance(raw_info_id, str) and raw_info_id
                else f"info_{uuid4().hex[:12]}"
            )
            new_info_ids = {resolved_info_id}
            for tool_call in tool_calls:
                raw_sys = tool_call.get("sys", {})
                if not isinstance(raw_sys, dict):
                    raise ValueError("Persisted tool-call sys must be an object.")
                tool_info_id = str(raw_sys.get("info_id", "")).strip()
                if not tool_info_id:
                    raise ValueError("Persisted tool call requires sys.info_id.")
                if tool_info_id in new_info_ids:
                    raise ValueError(f"Duplicate information ID: {tool_info_id}")
                new_info_ids.add(tool_info_id)
            collisions = known_info_ids & new_info_ids
            if collisions:
                raise ValueError(
                    "Duplicate information IDs: " + ", ".join(sorted(collisions))
                )
            record = MessageRecord(
                sys=InformationMetadata(
                    info_id=resolved_info_id,
                    parent_id=(
                        str(raw_parent_id) if raw_parent_id is not None else None
                    ),
                ),
                role=str(payload.get("role", "")),
                content=str(payload.get("content", "")),
                created_at=utc_now_iso(),
                name=str(raw_name) if raw_name is not None else None,
                tool_calls=tool_calls,
            )
            records.append(record)
            resolved_agent.messages.append(record)
            known_info_ids.update(new_info_ids)

        session.updated_at = utc_now_iso()
        self._storage.sessions.save(session)
        return records

    def _save_agent_start_heads_up(
        self,
        session_id: str,
        agent_id: str,
    ) -> MessageRecord:
        """Persist backend-generated runtime context for the model.

        This message is saved once at session creation and becomes part of the
        model conversation. It is not a user-visible assistant response; clients
        should treat `system` messages as backend context.
        """

        agent = self.get_agent(session_id, agent_id)
        environment = collect_runtime_environment_info()
        environment["current_working_directory"] = agent.workspace
        return self.save_message(
            session_id=session_id,
            agent_id=agent_id,
            role="system",
            content=format_runtime_environment_heads_up(environment),
        )

    def list_messages(
        self,
        session_id: str,
        agent_id: str | None = None,
        *,
        include_all_agents: bool = False,
    ) -> list[MessageRecord]:
        """Return one agent's context, or every agent message when requested."""

        session = self.get_session(session_id)
        if include_all_agents:
            return [
                message
                for agent in session.agents.values()
                for message in agent.messages
            ]
        resolved_agent_id = agent_id or session.main_agent_id
        return list(self._find_agent(session, resolved_agent_id).messages)

    def _build_agent_record(
        self,
        *,
        agent_id: str,
        agent_type: str,
        agent_config: dict[str, object],
        parent_agent_id: str | None,
        task_name: str | None,
        appended_message: str | None,
        timestamp: str,
        metadata: dict[str, object] | None = None,
        workspace: str | None = None,
    ) -> AgentRecord:
        properties = self._config_manager.resolve_agent_properties(
            agent_config,
            workspace=workspace or self._workspace,
            appended_message=appended_message,
        )
        return AgentRecord(
            agent_id=agent_id,
            agent_type=agent_type,
            workspace=str(properties["workspace"]),
            model=str(properties["model"]),
            adapter_type=str(properties["adapter_type"]),
            credential_name=str(properties["credential_name"]),
            appended_message=(
                str(properties["appended_message"])
                if properties["appended_message"] is not None
                else None
            ),
            parent_agent_id=parent_agent_id,
            task_name=task_name,
            config=self._behavior_config(agent_config),
            metadata=dict(metadata or {}),
            created_at=timestamp,
            updated_at=timestamp,
        )

    def _recover_interrupted_command_tool_calls(self) -> None:
        """Mark direct calls left running by a prior process as interrupted."""

        for session in self._storage.sessions.list_all():
            changed = False
            timestamp = utc_now_iso()
            for record in session.command_tool_calls:
                if record.status != "running":
                    continue
                record.status = "interrupted"
                record.completed_at = timestamp
                record.result = {
                    "tool_name": record.tool_name,
                    "success": False,
                    "return_code": None,
                    "output": {},
                    "error": "Tool call was interrupted before the session was recovered.",
                }
                changed = True
            if changed:
                session.updated_at = timestamp
                self._storage.sessions.save(session)

    def _apply_agent_config(
        self,
        agent: AgentRecord,
        agent_config: dict[str, object],
    ) -> None:
        properties = self._config_manager.resolve_agent_properties(
            agent_config,
            workspace=agent.workspace or self._workspace,
            appended_message=agent.appended_message,
        )
        agent.config = self._behavior_config(agent_config)
        agent.workspace = str(properties["workspace"])
        agent.model = str(properties["model"])
        agent.adapter_type = str(properties["adapter_type"])
        agent.credential_name = str(properties["credential_name"])
        agent.updated_at = utc_now_iso()

    @staticmethod
    def _apply_explicit_agent_properties(
        agent: AgentRecord,
        properties: dict[str, str | None],
    ) -> None:
        """Apply non-empty first-class overrides when creating an agent."""

        for name in ("workspace", "model", "adapter_type", "credential_name"):
            raw_value = properties.get(name)
            if raw_value is None:
                continue
            value = str(raw_value).strip()
            if not value:
                raise ValueError(f"Agent {name} must be a non-empty string.")
            if name == "adapter_type":
                value = value.lower()
            setattr(agent, name, value)

    @staticmethod
    def _behavior_config(agent_config: dict[str, object]) -> dict[str, object]:
        """Keep behavioral settings separate from first-class agent properties."""

        return {
            key: value
            for key, value in agent_config.items()
            if key not in _FIRST_CLASS_AGENT_CONFIG_KEYS
        }

    @staticmethod
    def _effective_agent_config(agent: AgentRecord) -> dict[str, object]:
        """Compose the provider-neutral runtime config for one agent."""

        config = dict(agent.config)
        config.update(
            {
                "model": agent.model,
                "adapter_type": agent.adapter_type,
                "credential_name": agent.credential_name,
            }
        )
        return config

    @staticmethod
    def _find_agent(session: SessionRecord, agent_id: str) -> AgentRecord:
        agent = session.agents.get(agent_id)
        if agent is None:
            raise AgentNotFoundError(
                f"Unknown agent '{agent_id}' in session '{session.session_id}'."
            )
        return agent

    @staticmethod
    def _collect_information_ids(session: SessionRecord) -> set[str]:
        """Collect every persisted message and tool-call information ID."""

        info_ids: set[str] = set()
        for agent in session.agents.values():
            for message in agent.messages:
                info_ids.add(message.sys.info_id)
                for tool_call in message.tool_calls:
                    raw_sys = tool_call.get("sys", {})
                    if isinstance(raw_sys, dict):
                        info_id = str(raw_sys.get("info_id", "")).strip()
                        if info_id:
                            info_ids.add(info_id)
        return info_ids
