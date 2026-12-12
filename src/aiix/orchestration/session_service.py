"""Session service for the aiix prototype."""

from __future__ import annotations

import threading
from functools import wraps
from typing import TYPE_CHECKING, Callable
from uuid import uuid4

from aiix.config.session_config import NORMAL_ENGINE, SessionConfigManager
from aiix.domain.models import (
    AgentRecord,
    CommandToolCallRecord,
    MessageRecord,
    SessionRecord,
)
from aiix.domain.inference import InformationMetadata
from aiix.domain.protocol import utc_now_iso
from aiix.config.session_config import TOPIC_CONTEXT_ENGINE
from aiix.domain.context_graph import (
    ContextGraph,
    tool_call_message_ids,
    validate_transcript_references,
)
from aiix.domain.context_indexer import index_records
from aiix.domain.topics import TopicSegment
from aiix.runtime.runtime_environment import (
    collect_runtime_environment_info,
    format_runtime_environment_heads_up,
)
from aiix.storage.base import StorageProvider

if TYPE_CHECKING:
    from aiix.runtime.runtime_registry import RuntimeReconciliationReport

_FIRST_CLASS_AGENT_CONFIG_KEYS = {"model", "adapter_type", "credential_name"}


class SessionNotFoundError(RuntimeError):
    """Raised when a requested session does not exist."""


class AgentNotFoundError(RuntimeError):
    """Raised when a requested agent does not exist inside a session."""


def _serialised(method):
    """Serialise one session read-modify-write against concurrent agents.

    A session record is loaded fresh from disk on every `get_session`, mutated, and
    saved back **whole**. Two agents in one session that read the same version, change
    different parts of it, and save will therefore have the later write silently
    discard the earlier one — no error, just an update that is gone, and an agent
    carrying on against state that no longer says what it believes.

    This is not a cross-session concern: sessions are separate files. It is the
    multi-agent case *inside* one session, where a parent and its subagents share a
    record and run at the same time by design.

    The lock is an `RLock`, so a decorated method may call another one. It must be held
    across the **load** as well as the save: wrapping only the mutation leaves exactly
    the window that loses the update.

    Four methods take the same lock inline instead of through this decorator —
    `set_pending_tool_interaction`, `clear_pending_tool_interaction`,
    `begin_turn_recovery`, `finish_turn_recovery`. They were already correct and are
    left as they are; grepping for `@_serialised` alone will therefore under-report.
    **Every method that saves a session record holds this lock across its load**, and a
    new one must too.
    """

    @wraps(method)
    def guarded(self, *args, **kwargs):
        with self._message_lock:
            return method(self, *args, **kwargs)

    return guarded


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
        self._message_lock = threading.RLock()
        self._recover_interrupted_command_tool_calls()
        self._recover_active_turns()
        self._recover_pending_tool_interactions()

    @_serialised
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
        resolved_session_id = session_id or f"sess_{uuid4().hex[:12]}"
        main_runtime_id = f"runtime_agent_{uuid4().hex[:12]}"
        resolved_workspace = str(workspace or self._workspace).strip()
        if not resolved_workspace:
            raise ValueError("Session workspace must be a non-empty string.")
        resolved_config = self._config_manager.resolve_config(session_config)
        main_agent = self._build_agent_record(
            runtime_id=main_runtime_id,
            agent_area=str(resolved_config.get("agent_area") or ""),
            agent_config=resolved_config,
            parent_runtime_id=None,
            task_name=None,
            appended_message=None,
            timestamp=timestamp,
            workspace=resolved_workspace,
        )
        if str(resolved_config.get("engine") or "") != TOPIC_CONTEXT_ENGINE:
            # The topic context engine seeds its own first topic at triage.
            main_agent.context_graph = ContextGraph.seeded(at=timestamp, root_topic=True)
        session = SessionRecord(
            session_id=resolved_session_id,
            title=title,
            status="active",
            workspace=resolved_workspace,
            updated_at=timestamp,
            main_runtime_id=main_agent.runtime_id,
            runtime_ids=[main_runtime_id],
            agents={main_agent.runtime_id: main_agent},
            session_metadata={},
            recovery_payload={},
        )
        self._storage.sessions.save(session)
        self._save_agent_start_heads_up(session.session_id, main_agent.runtime_id)
        return self.get_session(session.session_id)

    def get_session(self, session_id: str) -> SessionRecord:
        """Load one session or raise a clear domain error."""

        session = self._storage.sessions.load(session_id)
        if session is None:
            raise SessionNotFoundError(f"Unknown session: {session_id}")
        return self._hydrate_session(session)

    @_serialised
    def create_agent(
        self,
        session_id: str,
        *,
        agent_area: str,
        agent_config: dict[str, object] | None = None,
        parent_runtime_id: str | None = None,
        task_name: str | None = None,
        model: str | None = None,
        appended_message: str | None = None,
        runtime_id: str | None = None,
        metadata: dict[str, object] | None = None,
        workspace: str | None = None,
    ) -> AgentRecord:
        """Create one independently configured agent inside an existing session.

        `workspace` gives a child agent its own workspace instead of the session's;
        only a module area's workspace provider supplies one.
        """

        session = self.get_session(session_id)
        if workspace is not None and parent_runtime_id is None:
            raise ValueError("Only a child agent may have its own workspace.")
        if parent_runtime_id is not None:
            self._find_agent(session, parent_runtime_id)
        config_override = dict(agent_config or {})
        if model is not None:
            config_override["model"] = model
        resolved_config = self._config_manager.resolve_config(config_override)
        timestamp = utc_now_iso()
        agent = self._build_agent_record(
            runtime_id=runtime_id or f"runtime_agent_{uuid4().hex[:12]}",
            agent_area=agent_area,
            agent_config=resolved_config,
            parent_runtime_id=parent_runtime_id,
            task_name=task_name,
            appended_message=appended_message,
            timestamp=timestamp,
            metadata=metadata,
            workspace=workspace or session.workspace,
        )
        agent.workspace_override = workspace or None
        if agent.runtime_id in session.runtime_ids:
            raise ValueError(f"Runtime already exists in session: {agent.runtime_id}")
        # Every child runs in the degenerate `top_root` policy (D6); its graph is the
        # inner subgraph of the parent's subagent node, stored here (G3).
        agent.context_graph = ContextGraph.seeded(at=timestamp, root_topic=True)
        session.agents[agent.runtime_id] = agent
        session.runtime_ids.append(agent.runtime_id)
        session.updated_at = timestamp
        self._storage.sessions.save(session)
        self._save_agent_start_heads_up(session_id, agent.runtime_id)
        return self.get_agent(session_id, agent.runtime_id)

    def get_agent(self, session_id: str, runtime_id: str | None = None) -> AgentRecord:
        """Return one agent from a session, defaulting to its main agent."""

        session = self.get_session(session_id)
        return self._find_agent(session, runtime_id or session.main_runtime_id)

    def list_agents(self, session_id: str) -> list[AgentRecord]:
        """Return all agents contained by one session."""

        return list(self.get_session(session_id).agents.values())

    def get_agent_config(
        self,
        session_id: str,
        runtime_id: str | None = None,
    ) -> dict[str, object]:
        """Return the independently persisted config for one session agent."""

        return self._effective_agent_config(self.get_agent(session_id, runtime_id))

    @_serialised
    def update_agent_config(
        self,
        session_id: str,
        runtime_id: str,
        agent_config: dict[str, object] | None = None,
        *,
        properties: dict[str, object] | None = None,
    ) -> AgentRecord:
        """Update one agent's behavior, selected model, or appended prompt."""

        session = self.get_session(session_id)
        agent = self._find_agent(session, runtime_id)
        provided = properties or {}
        unsupported = set(provided) - {"model", "appended_message"}
        if unsupported:
            raise ValueError(
                "Unsupported agent properties: " + ", ".join(sorted(unsupported))
            )
        config_override = dict(agent_config or {})
        if "model" in provided:
            config_override["model"] = provided["model"]
        resolved_config = self._config_manager.resolve_config(
            override=config_override,
            base_config=self._effective_agent_config(agent),
        )
        self._apply_agent_config(agent, resolved_config)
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

    @_serialised
    def update_agent_metadata(
        self,
        session_id: str,
        runtime_id: str,
        metadata: dict[str, object],
        *,
        merge: bool = True,
    ) -> AgentRecord:
        """Persist status and accounting metadata for one agent."""

        session = self.get_session(session_id)
        agent = self._find_agent(session, runtime_id)
        if merge:
            updated = dict(agent.metadata)
            updated.update(metadata)
            agent.metadata = updated
        else:
            agent.metadata = dict(metadata)
        agent.updated_at = utc_now_iso()
        session.updated_at = agent.updated_at
        if runtime_id == session.main_runtime_id:
            session.session_metadata = dict(agent.metadata)
        self._storage.sessions.save(session)
        return agent

    @_serialised
    def start_command_tool_call(
        self,
        session_id: str,
        *,
        runtime_id: str,
        tool_name: str,
        arguments: dict[str, object],
        command_call_id: str | None = None,
    ) -> CommandToolCallRecord:
        """Persist a running interface-originated direct tool call."""

        session = self.get_session(session_id)
        self._find_agent(session, runtime_id)
        resolved_tool_name = tool_name.strip()
        if not resolved_tool_name:
            raise ValueError("Command tool-call name must not be empty.")
        record = CommandToolCallRecord(
            command_call_id=command_call_id or f"cmdtool_{uuid4().hex[:12]}",
            source_runtime_id=runtime_id,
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

    @_serialised
    def finish_command_tool_call(
        self,
        session_id: str,
        command_call_id: str,
        *,
        result: dict[str, object],
        spawned_runtime_ids: list[str] | None = None,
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
        resolved_spawned_ids = list(spawned_runtime_ids or [])
        missing_agents = [
            runtime_id
            for runtime_id in resolved_spawned_ids
            if runtime_id not in session.agents
        ]
        if missing_agents:
            raise ValueError(
                "Command tool call references missing spawned agents: "
                + ", ".join(missing_agents)
            )
        record.result = dict(result)
        record.spawned_runtime_ids = resolved_spawned_ids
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

        return [
            self._hydrate_session(session)
            for session in self._storage.sessions.list_all()
        ]

    @_serialised
    def touch_session(self, session_id: str, status: str | None = None) -> SessionRecord:
        """Update a session timestamp and optionally adjust its status."""

        session = self.get_session(session_id)
        session.updated_at = utc_now_iso()
        if status is not None:
            session.status = status
        self._storage.sessions.save(session)
        return session

    @_serialised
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
        main_agent = self._find_agent(session, session.main_runtime_id)
        resolved_config = self._config_manager.resolve_config(
            override=session_config,
            base_config=self._effective_agent_config(main_agent),
        )
        self._apply_agent_config(main_agent, resolved_config)
        session.updated_at = utc_now_iso()
        self._storage.sessions.save(session)
        return session

    @_serialised
    def update_session_title(self, session_id: str, title: str) -> SessionRecord:
        """Update the stored title for one session."""

        session = self.get_session(session_id)
        session.title = title
        session.updated_at = utc_now_iso()
        self._storage.sessions.save(session)
        return session

    @_serialised
    def apply_triage_result(
        self,
        session_id: str,
        title: str,
        triage_config: dict[str, object],
    ) -> SessionRecord:
        """Apply triage-selected title and config fields to one session.

        Triage chooses the working area for a new session. Persisting the title
        and area keeps the session stable until a future explicit area change.
        """

        session = self.get_session(session_id)
        session.title = title
        main_agent = self._find_agent(session, session.main_runtime_id)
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
            self._find_agent(session, session.main_runtime_id)
        )

    @_serialised
    def update_recovery_payload(self, session_id: str, payload: dict[str, object]) -> SessionRecord:
        """Replace the stored recovery payload for one session."""

        session = self.get_session(session_id)
        session.recovery_payload = dict(payload)
        session.updated_at = utc_now_iso()
        self._storage.sessions.save(session)
        return session

    def get_pending_tool_interaction(
        self,
        session_id: str,
        signature: str,
    ) -> dict[str, object] | None:
        """Return one paused tool interaction, or None if nothing is pending for it.

        The durable record *is* the index of what is awaiting a decision — there is no
        side table. Whoever validates an incoming decision reads the options and the
        waiting runtime from here.
        """

        try:
            session = self.get_session(session_id)
        except Exception:  # noqa: BLE001
            return None
        pending = session.recovery_payload.get("pending_tool_interactions", {})
        if not isinstance(pending, dict):
            return None
        interaction = pending.get(signature)
        return dict(interaction) if isinstance(interaction, dict) else None

    def last_tool_interaction(self, session_id: str) -> dict[str, object] | None:
        """Return the most recently resolved tool interaction, if any.

        `clear_pending_tool_interaction` retains exactly one, deliberately bounded.
        That is enough to tell a *stale* decision — an answer to something already
        decided — from an *unknown* one, for the case that actually happens: a frontend
        answering the prompt it just answered.
        """

        try:
            session = self.get_session(session_id)
        except Exception:  # noqa: BLE001
            return None
        last = session.recovery_payload.get("last_tool_interaction")
        return dict(last) if isinstance(last, dict) else None

    def list_pending_tool_interactions(
        self,
        session_id: str,
    ) -> dict[str, dict[str, object]]:
        """Return every paused tool interaction in one session, by signature."""

        try:
            session = self.get_session(session_id)
        except Exception:  # noqa: BLE001
            return {}
        pending = session.recovery_payload.get("pending_tool_interactions", {})
        if not isinstance(pending, dict):
            return {}
        return {
            str(signature): dict(interaction)
            for signature, interaction in pending.items()
            if isinstance(interaction, dict)
        }

    def set_pending_tool_interaction(
        self,
        session_id: str,
        signature: str,
        interaction: dict[str, object],
    ) -> SessionRecord:
        """Persist one paused tool interaction in session recovery metadata."""

        with self._message_lock:
            session = self.get_session(session_id)
            recovery = dict(session.recovery_payload)
            pending = dict(recovery.get("pending_tool_interactions", {}))
            if signature in pending:
                raise ValueError(f"Tool interaction is already pending: {signature}")
            pending[signature] = dict(interaction)
            recovery["pending_tool_interactions"] = pending
            session.recovery_payload = recovery
            session.updated_at = utc_now_iso()
            self._storage.sessions.save(session)
            return session

    def begin_turn_recovery(
        self,
        session_id: str,
        runtime_id: str,
        turn_signature: str,
        frontend_signature: str | None,
    ) -> SessionRecord:
        """Record minimal identity needed to explain an interrupted active turn."""

        with self._message_lock:
            session = self.get_session(session_id)
            recovery = dict(session.recovery_payload)
            existing = recovery.get("active_turn")
            if isinstance(existing, dict):
                raise RuntimeError("Session recovery already records an active turn.")
            timestamp = utc_now_iso()
            recovery["active_turn"] = {
                "runtime_id": runtime_id,
                "turn_signature": turn_signature,
                "frontend_signature": frontend_signature,
                "status": "running",
                "started_at": timestamp,
                "updated_at": timestamp,
            }
            session.recovery_payload = recovery
            session.updated_at = timestamp
            self._storage.sessions.save(session)
            return session

    def finish_turn_recovery(
        self,
        session_id: str,
        turn_signature: str,
        status: str,
    ) -> SessionRecord:
        """Clear the matching active turn and retain its bounded terminal summary."""

        with self._message_lock:
            session = self.get_session(session_id)
            recovery = dict(session.recovery_payload)
            active = recovery.get("active_turn")
            if not isinstance(active, dict):
                return session
            if str(active.get("turn_signature")) != turn_signature:
                raise RuntimeError("Active recovery turn signature does not match.")
            timestamp = utc_now_iso()
            recovery.pop("active_turn", None)
            recovery["last_turn"] = {
                **active,
                "status": status,
                "updated_at": timestamp,
                "finished_at": timestamp,
            }
            session.recovery_payload = recovery
            session.updated_at = timestamp
            self._storage.sessions.save(session)
            return session

    def clear_pending_tool_interaction(
        self,
        session_id: str,
        signature: str,
        *,
        outcome: str,
        message: str | None = None,
    ) -> SessionRecord:
        """Remove one resolved interaction and retain a bounded last outcome."""

        with self._message_lock:
            session = self.get_session(session_id)
            recovery = dict(session.recovery_payload)
            pending = dict(recovery.get("pending_tool_interactions", {}))
            interaction = pending.pop(signature, None)
            recovery["pending_tool_interactions"] = pending
            if isinstance(interaction, dict):
                recovery["last_tool_interaction"] = {
                    **interaction,
                    "status": outcome,
                    "message": message,
                    "resolved_at": utc_now_iso(),
                }
            session.recovery_payload = recovery
            session.updated_at = utc_now_iso()
            self._storage.sessions.save(session)
            return session

    @_serialised
    def register_runtime(self, session_id: str, runtime_id: str) -> SessionRecord:
        """Register a newly created non-agent runtime in its owning session."""

        if not runtime_id:
            raise ValueError("A runtime_id is required.")
        session = self.get_session(session_id)
        if runtime_id in session.runtime_ids:
            raise ValueError(f"Runtime is already registered: {runtime_id}")
        session.runtime_ids.append(runtime_id)
        session.updated_at = utc_now_iso()
        self._storage.sessions.save(session)
        return session

    @_serialised
    def record_runtime_reconciliation(
        self,
        report: "RuntimeReconciliationReport",
    ) -> None:
        """Attach startup runtime repairs to their owning session records.

        This is operational recovery metadata, not a replayable runtime result.
        It lets a resumed session explain why an in-process turn, subagent, or
        tool host disappeared without copying tool/model output into the minimal
        runtime lifecycle record.
        """

        entries_by_session: dict[str, list[object]] = {}
        for entry in report.entries:
            # Process-shared runtimes, such as shell execution and internet access,
            # deliberately have no owning session. Their reconciled lifecycle record
            # remains queryable through the runtime repository, but there is no
            # session JSON in which to project the same metadata.
            if entry.session_id is None:
                continue
            entries_by_session.setdefault(entry.session_id, []).append(entry)

        for session_id, entries in entries_by_session.items():
            try:
                session = self.get_session(session_id)
            except SessionNotFoundError:
                # Keep the orphaned RuntimeRecord queryable even when its owning
                # session file is missing or invalid.
                continue
            serialized_entries: list[dict[str, object]] = []
            for entry in entries:
                execution_status = (
                    "interrupted" if entry.previous_status == "active" else "abandoned"
                )
                serialized = {
                    "runtime_id": entry.runtime_id,
                    "runtime_kind": entry.runtime_kind,
                    "previous_status": entry.previous_status,
                    "status": entry.status,
                    "action": entry.action,
                    "execution_status": execution_status,
                }
                serialized_entries.append(serialized)
                agent = session.agents.get(entry.runtime_id)
                if agent is not None:
                    agent.metadata["runtime_recovery"] = {
                        **serialized,
                        "reconciled_at": report.reconciled_at,
                    }
                    agent.updated_at = report.reconciled_at

            recovery_payload = dict(session.recovery_payload)
            recovery_payload["runtime_reconciliation"] = {
                "reconciled_at": report.reconciled_at,
                "runtimes": serialized_entries,
            }
            session.recovery_payload = recovery_payload
            session.updated_at = report.reconciled_at
            self._storage.sessions.save(session)

    def get_session_metadata(self, session_id: str) -> dict[str, object]:
        """Return the stored session metadata for one session."""

        session = self.get_session(session_id)
        return dict(session.session_metadata)

    @_serialised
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
        origin: str | None = None,
        kind: str = "message",
        parent_id: str | None = None,
        name: str | None = None,
        tool_calls: list[dict[str, object]] | None = None,
        runtime_id: str | None = None,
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
                    "origin": origin or role,
                    "kind": kind,
                    "info_id": info_id,
                    "parent_id": parent_id,
                    "name": name,
                    "tool_calls": list(tool_calls or []),
                    "runtime_id": runtime_id,
                }
            ],
        )[0]

    def save_messages(
        self,
        session_id: str,
        messages: list[dict[str, object]],
        runtime_id: str | None = None,
    ) -> list[MessageRecord]:
        """Persist an ordered batch of model-facing messages in one session write.

        A model may request multiple tools in one assistant response. Saving the
        assistant request and all corresponding tool results together prevents a
        resumed session from observing a partially persisted provider turn.
        """

        with self._message_lock:
            return self._save_messages_locked(session_id, messages, runtime_id)

    def save_message_once(
        self,
        session_id: str,
        runtime_id: str,
        *,
        info_id: str,
        role: str,
        content: str,
        origin: str | None = None,
        kind: str = "message",
        parent_id: str | None = None,
    ) -> tuple[MessageRecord, bool]:
        """Persist one deterministic backend message exactly once.

        The caller may safely retry after a crash: an existing message with the
        same information ID is returned instead of being appended again. A
        conflicting reuse of the ID remains an error.
        """

        with self._message_lock:
            session = self.get_session(session_id)
            target = self._find_agent(session, runtime_id)
            for agent in session.agents.values():
                for message in agent.messages:
                    if message.sys.info_id != info_id:
                        continue
                    if (
                        agent.runtime_id != runtime_id
                        or message.role != role
                        or message.content != content
                        or message.origin != (origin or role)
                        or message.kind != kind
                    ):
                        raise ValueError(
                            f"Information ID '{info_id}' is already used by another message."
                        )
                    return message, False
            records = self._save_messages_locked(
                session_id,
                [
                    {
                        "role": role,
                        "content": content,
                        "origin": origin or role,
                        "kind": kind,
                        "info_id": info_id,
                        "parent_id": parent_id,
                        "runtime_id": target.runtime_id,
                    }
                ],
                target.runtime_id,
            )
            return records[0], True

    # -- Topic state -----------------------------------------------------------

    @staticmethod
    def session_agent_engine(session: SessionRecord) -> str:
        """Return which engine runs one session's turns."""

        main_agent = session.agents.get(session.main_runtime_id)
        raw_engine = (main_agent.config or {}).get("engine") if main_agent else None
        engine = str(raw_engine).strip() if isinstance(raw_engine, str) else ""
        return engine or NORMAL_ENGINE

    def get_agent_engine(self, session_id: str) -> str:
        """Return the stored engine name for one session."""

        return self.session_agent_engine(self.get_session(session_id))

    def get_context_graph(
        self,
        session_id: str,
        runtime_id: str | None = None,
    ) -> ContextGraph | None:
        """Return a read snapshot of one agent's context graph (default: main)."""

        session = self.get_session(session_id)
        agent = self._find_agent(session, runtime_id or session.main_runtime_id)
        return agent.context_graph

    @_serialised
    def mutate_context_graph(
        self,
        session_id: str,
        mutator: "Callable[[ContextGraph, SessionRecord], None]",
        runtime_id: str | None = None,
    ) -> ContextGraph:
        """Read-modify-write one agent's context graph under the session lock.

        Graph mutations are read-modify-writes of the same self-contained session
        record every other writer shares, so they must run under the same lock. This
        is the *only* primitive that changes a graph; `TopicService` composes it and
        never holds a lock of its own. An agent without a graph is seeded with the
        prompt root first.
        """

        session = self.get_session(session_id)
        agent = self._find_agent(session, runtime_id or session.main_runtime_id)
        if agent.context_graph is None:
            agent.context_graph = ContextGraph.seeded(at=utc_now_iso())
        mutator(agent.context_graph, session)
        # Re-validate before the write. A session whose stored JSON no longer parses
        # is not merely wrong, it is *invisible*: the repository skips unsupported
        # files, so an invalid graph mutation would silently erase the session from
        # every listing. Failing the mutation instead keeps the last good record.
        self._validate_graph(agent)
        session.updated_at = utc_now_iso()
        self._storage.sessions.save(session)
        return agent.context_graph

    @staticmethod
    def _validate_graph(agent: AgentRecord) -> None:
        """Re-validate one agent's graph exactly as a session load would."""

        if agent.context_graph is None:
            return
        validate_transcript_references(
            ContextGraph.from_dict(agent.context_graph.to_dict()),
            [message.sys.info_id for message in agent.messages],
            tool_call_message_ids(agent.messages),
        )

    def _index_graphs(self, batches: dict[str, tuple[AgentRecord, list[MessageRecord]]]) -> None:
        """Index each agent's freshly appended records into its context graph.

        Indexing may never fail a save: a graph the indexer would leave invalid is
        restored to its pre-index state, and the exchange simply stays unindexed.
        """

        for agent, records in batches.values():
            graph = agent.context_graph
            if graph is None:
                continue
            before = graph.to_dict()
            try:
                changed = index_records(
                    graph,
                    agent.messages,
                    records,
                    at=utc_now_iso(),
                    parent_runtime_id=agent.parent_runtime_id,
                )
                if changed:
                    self._validate_graph(agent)
            except (ValueError, KeyError, TypeError):
                agent.context_graph = ContextGraph.from_dict(before)

    @staticmethod
    def _graph_open_segment(agent: AgentRecord) -> TopicSegment | None:
        """Return the segment new transcript messages of `agent` join, if any.

        This is the linchpin of `D2`: membership is assigned by the single writer
        that already owns message persistence, atomically with the append, so a
        message can never exist unassigned except across a crash window.
        """

        graph = agent.context_graph
        if graph is None:
            return None
        active = graph.focus_node()
        if active is None:
            return None
        segment = active.open_segment
        if segment is None:
            # `T1` says the active node always owns an open segment. If a crash left
            # it without one, opening it here is the same repair hydrate would do,
            # applied at the moment it actually matters.
            segment = TopicSegment()
            active.segments.append(segment)
        return segment

    def _save_messages_locked(
        self,
        session_id: str,
        messages: list[dict[str, object]],
        runtime_id: str | None,
    ) -> list[MessageRecord]:
        """Implement message persistence while `_message_lock` is held."""

        session = self.get_session(session_id)
        default_runtime_id = runtime_id or session.main_runtime_id
        self._find_agent(session, default_runtime_id)
        known_info_ids = self._collect_information_ids(session)
        records: list[MessageRecord] = []
        batches: dict[str, tuple[AgentRecord, list[MessageRecord]]] = {}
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
            raw_runtime_id = payload.get("runtime_id")
            resolved_runtime_id = (
                str(raw_runtime_id)
                if isinstance(raw_runtime_id, str) and raw_runtime_id
                else default_runtime_id
            )
            resolved_agent = self._find_agent(session, resolved_runtime_id)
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
                origin=str(payload.get("origin", "")),
                kind=str(payload.get("kind", "message")),
                name=str(raw_name) if raw_name is not None else None,
                tool_calls=tool_calls,
            )
            records.append(record)
            resolved_agent.messages.append(record)
            batches.setdefault(resolved_agent.runtime_id, (resolved_agent, []))[1].append(record)
            known_info_ids.update(new_info_ids)
            open_segment = self._graph_open_segment(resolved_agent)
            if open_segment is not None and open_segment.is_empty:
                # An open segment already resolves through the end of the
                # transcript, so only its *first* message has to be recorded.
                open_segment.first_info_id = record.sys.info_id

        self._index_graphs(batches)
        session.updated_at = utc_now_iso()
        self._storage.sessions.save(session)
        return records

    def _save_agent_start_heads_up(
        self,
        session_id: str,
        runtime_id: str,
    ) -> MessageRecord:
        """Persist backend-generated runtime context for the model.

        This message is saved once at session creation and becomes part of the
        model conversation. It is not a user-visible assistant response; clients
        should treat `system` messages as backend context.
        """

        agent = self.get_agent(session_id, runtime_id)
        environment = collect_runtime_environment_info()
        environment["current_working_directory"] = agent.workspace
        return self.save_message(
            session_id=session_id,
            runtime_id=runtime_id,
            role="system",
            origin="system",
            content=format_runtime_environment_heads_up(environment),
        )

    def list_messages(
        self,
        session_id: str,
        runtime_id: str | None = None,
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
        resolved_runtime_id = runtime_id or session.main_runtime_id
        return list(self._find_agent(session, resolved_runtime_id).messages)

    def _build_agent_record(
        self,
        *,
        runtime_id: str,
        agent_area: str,
        agent_config: dict[str, object],
        parent_runtime_id: str | None,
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
            runtime_id=runtime_id,
            agent_area=agent_area,
            workspace=str(properties["workspace"]),
            model=str(properties["model"]),
            adapter_type=str(properties["adapter_type"]),
            credential_name=str(properties["credential_name"]),
            appended_message=(
                str(properties["appended_message"])
                if properties["appended_message"] is not None
                else None
            ),
            parent_runtime_id=parent_runtime_id,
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

    def _hydrate_session(self, session: SessionRecord) -> SessionRecord:
        """Resolve non-persisted agent properties for runtime consumers."""

        for agent in session.agents.values():
            agent.workspace = agent.workspace_override or session.workspace
            try:
                base_config = self._effective_agent_config(agent)
                if agent.parent_runtime_id:
                    old = base_config.get("agent_area") or agent.agent_area
                    renamed = {"software_engineering": "coder", "code_review": "code_reviewer",
                               "internet_research": "internet_researcher"}
                    if old in renamed:
                        base_config["agent_area"] = renamed[old]
                if not base_config.get("agent_area") and agent.agent_area:
                    base_config["agent_area"] = (
                        self._config_manager.normalize_area_name(agent.agent_area)
                    )
                resolved_config = self._config_manager.resolve_config(
                    base_config=base_config,
                )
                if agent.parent_runtime_id and resolved_config.get("agent_area") in renamed:
                    resolved_config["agent_area"] = renamed[resolved_config["agent_area"]]
                self._apply_agent_config(agent, resolved_config)
            except ValueError:
                # Keep the record inspectable. The normal configuration path will
                # report the unknown model before a provider request is attempted.
                agent.adapter_type = ""
                agent.credential_name = ""
                continue
        return session

    def _recover_pending_tool_interactions(self) -> None:
        """Turn pre-crash confirmation waits into explicit interrupted metadata."""

        for session in self._storage.sessions.list_all():
            recovery = dict(session.recovery_payload)
            raw_pending = recovery.get("pending_tool_interactions", {})
            pending = dict(raw_pending) if isinstance(raw_pending, dict) else {}
            if not pending:
                continue
            timestamp = utc_now_iso()
            recovery["pending_tool_interactions"] = {}
            recovery["interrupted_tool_interactions"] = [
                {
                    **dict(interaction),
                    "signature": signature,
                    "status": "interrupted",
                    "message": "Tool confirmation was interrupted by process recovery.",
                    "reconciled_at": timestamp,
                }
                for signature, interaction in pending.items()
                if isinstance(interaction, dict)
            ]
            session.recovery_payload = recovery
            session.updated_at = timestamp
            self._storage.sessions.save(session)

    def _recover_active_turns(self) -> None:
        """Reconcile a pre-crash active turn as interrupted without replaying it."""

        for session in self._storage.sessions.list_all():
            recovery = dict(session.recovery_payload)
            active = recovery.get("active_turn")
            if not isinstance(active, dict):
                continue
            timestamp = utc_now_iso()
            recovery.pop("active_turn", None)
            interrupted = recovery.get("interrupted_turns", [])
            history = list(interrupted) if isinstance(interrupted, list) else []
            history.append(
                {
                    **active,
                    "status": "interrupted",
                    "message": "Agent turn was interrupted by process recovery.",
                    "reconciled_at": timestamp,
                }
            )
            recovery["interrupted_turns"] = history[-20:]
            recovery["last_turn"] = history[-1]
            session.recovery_payload = recovery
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
        resolved_area = agent_config.get("agent_area")
        if isinstance(resolved_area, str) and resolved_area.strip():
            agent.agent_area = resolved_area.strip()
        agent.workspace = str(properties["workspace"])
        agent.model = str(properties["model"])
        agent.adapter_type = str(properties["adapter_type"])
        agent.credential_name = str(properties["credential_name"])
        agent.updated_at = utc_now_iso()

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
    def _find_agent(session: SessionRecord, runtime_id: str) -> AgentRecord:
        agent = session.agents.get(runtime_id)
        if agent is None:
            raise AgentNotFoundError(
                f"Unknown agent '{runtime_id}' in session '{session.session_id}'."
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
