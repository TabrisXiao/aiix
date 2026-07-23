"""Core domain records for the aiix prototype."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any


@dataclass(slots=True)
class SessionRecord:
    """Represent one backend session/topic.

    The session record is self-contained: it holds its own conversation context
    (`messages`) and run history (`runs`) rather than pointing at separate stores.
    One session file is therefore everything needed to restore the session.
    """

    session_id: str
    title: str
    status: str
    updated_at: str
    session_config: dict[str, Any] = field(default_factory=dict)
    session_metadata: dict[str, Any] = field(default_factory=dict)
    recovery_payload: dict[str, Any] = field(default_factory=dict)
    messages: list["MessageRecord"] = field(default_factory=list)
    runs: list["RunRecord"] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        """Convert the record into a plain serializable dictionary."""

        return asdict(self)

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "SessionRecord":
        """Build a session record from stored JSON data."""

        return cls(
            session_id=str(payload["session_id"]),
            title=str(payload["title"]),
            status=str(payload["status"]),
            updated_at=str(payload["updated_at"]),
            session_config=dict(payload.get("session_config", {})),
            session_metadata=dict(payload.get("session_metadata", {})),
            recovery_payload=dict(payload.get("recovery_payload", {})),
            messages=[
                MessageRecord.from_dict(item) for item in payload.get("messages", []) or []
            ],
            runs=[RunRecord.from_dict(item) for item in payload.get("runs", []) or []],
        )


@dataclass(slots=True)
class RunRecord:
    """Represent one run inside a session."""

    run_id: str
    session_id: str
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
            session_id=str(payload["session_id"]),
            status=str(payload["status"]),
            started_at=str(payload["started_at"]),
            finished_at=payload.get("finished_at"),
        )


@dataclass(slots=True)
class MessageRecord:
    """Represent one user, assistant, or system message."""

    message_id: str
    session_id: str
    role: str
    content: str
    created_at: str

    def to_dict(self) -> dict[str, Any]:
        """Convert the record into a plain serializable dictionary."""

        return asdict(self)

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "MessageRecord":
        """Build a message record from stored JSON data."""

        return cls(
            message_id=str(payload["message_id"]),
            session_id=str(payload["session_id"]),
            role=str(payload["role"]),
            content=str(payload["content"]),
            created_at=str(payload["created_at"]),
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
