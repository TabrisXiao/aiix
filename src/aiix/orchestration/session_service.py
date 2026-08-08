"""Session service for the aiix prototype."""

from __future__ import annotations

from uuid import uuid4

from aiix.config.session_config import SessionConfigManager
from aiix.domain.models import MessageRecord, SessionRecord
from aiix.domain.protocol import utc_now_iso
from aiix.runtime.runtime_environment import format_runtime_environment_heads_up
from aiix.storage.base import StorageProvider


class SessionNotFoundError(RuntimeError):
    """Raised when a requested session does not exist."""


class SessionService:
    """Own session lifecycle rules for the backend.

    The service is intentionally small. It handles only session records and
    session-owned message persistence so the prototype can evolve gradually.
    """

    def __init__(self, storage: StorageProvider, config_manager: SessionConfigManager) -> None:
        """Store the dependencies used by the service."""

        self._storage = storage
        self._config_manager = config_manager

    def create_session(
        self,
        title: str,
        session_id: str | None = None,
        session_config: dict[str, object] | None = None,
    ) -> SessionRecord:
        """Create and persist a new session record.

        Keeping ID and timestamp creation here makes session defaults consistent
        across the backend.
        """

        timestamp = utc_now_iso()
        session = SessionRecord(
            session_id=session_id or f"sess_{uuid4().hex[:12]}",
            title=title,
            status="active",
            updated_at=timestamp,
            session_config=self._config_manager.resolve_config(session_config),
            session_metadata={},
            recovery_payload={},
        )
        self._storage.sessions.save(session)
        self._save_session_start_heads_up(session.session_id)
        return session

    def get_session(self, session_id: str) -> SessionRecord:
        """Load one session or raise a clear domain error."""

        session = self._storage.sessions.load(session_id)
        if session is None:
            raise SessionNotFoundError(f"Unknown session: {session_id}")
        return session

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
        session.session_config = self._config_manager.resolve_config(
            override=session_config,
            base_config=session.session_config,
        )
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
        session.session_config = self._config_manager.resolve_config(
            override=triage_config,
            base_config=session.session_config,
        )
        session.updated_at = utc_now_iso()
        self._storage.sessions.save(session)
        return session

    def get_session_config(self, session_id: str) -> dict[str, object]:
        """Return the resolved persisted config for one session."""

        return dict(self.get_session(session_id).session_config)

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
        message_id: str | None = None,
        *,
        tool_call_id: str | None = None,
        name: str | None = None,
        tool_calls: list[dict[str, object]] | None = None,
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
                    "message_id": message_id,
                    "tool_call_id": tool_call_id,
                    "name": name,
                    "tool_calls": list(tool_calls or []),
                }
            ],
        )[0]

    def save_messages(
        self,
        session_id: str,
        messages: list[dict[str, object]],
    ) -> list[MessageRecord]:
        """Persist an ordered batch of model-facing messages in one session write.

        A model may request multiple tools in one assistant response. Saving the
        assistant request and all corresponding tool results together prevents a
        resumed session from observing a partially persisted provider turn.
        """

        session = self.get_session(session_id)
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
            raw_message_id = payload.get("message_id")
            raw_tool_call_id = payload.get("tool_call_id")
            raw_name = payload.get("name")
            record = MessageRecord(
                message_id=(
                    str(raw_message_id)
                    if isinstance(raw_message_id, str) and raw_message_id
                    else f"msg_{uuid4().hex[:12]}"
                ),
                session_id=session_id,
                role=str(payload.get("role", "")),
                content=str(payload.get("content", "")),
                created_at=utc_now_iso(),
                tool_call_id=(
                    str(raw_tool_call_id) if raw_tool_call_id is not None else None
                ),
                name=str(raw_name) if raw_name is not None else None,
                tool_calls=tool_calls,
            )
            records.append(record)

        session.messages.extend(records)
        session.updated_at = utc_now_iso()
        self._storage.sessions.save(session)
        return records

    def _save_session_start_heads_up(self, session_id: str) -> MessageRecord:
        """Persist backend-generated runtime context for the model.

        This message is saved once at session creation and becomes part of the
        model conversation. It is not a user-visible assistant response; clients
        should treat `system` messages as backend context.
        """

        return self.save_message(
            session_id=session_id,
            role="system",
            content=format_runtime_environment_heads_up(),
        )

    def list_messages(self, session_id: str) -> list[MessageRecord]:
        """Return the session's conversation context in chronological order."""

        return list(self.get_session(session_id).messages)
