"""Storage contracts for the aiix prototype."""

from __future__ import annotations

from typing import Protocol

from aiix.domain.models import MemoryRecord, MessageRecord, RunRecord, SessionRecord, UserProfile


class SessionRepository(Protocol):
    """Define how session records are loaded and saved."""

    def save(self, session: SessionRecord) -> None:
        """Persist one session record."""

    def load(self, session_id: str) -> SessionRecord | None:
        """Load one session record if it exists."""

    def list_all(self) -> list[SessionRecord]:
        """Return every stored session record."""


class RunRepository(Protocol):
    """Define how run records are loaded and saved."""

    def save(self, run: RunRecord) -> None:
        """Persist one run record."""

    def load(self, run_id: str) -> RunRecord | None:
        """Load one run record if it exists."""

    def list_by_session(self, session_id: str) -> list[RunRecord]:
        """Return stored runs for one session."""


class MessageRepository(Protocol):
    """Define how message records are loaded and saved."""

    def save(self, message: MessageRecord) -> None:
        """Persist one message record."""

    def load(self, message_id: str) -> MessageRecord | None:
        """Load one message record if it exists."""

    def list_by_session(self, session_id: str) -> list[MessageRecord]:
        """Return stored messages for one session."""


class ProfileRepository(Protocol):
    """Define how the single local user profile is loaded and saved."""

    def save(self, profile: UserProfile) -> None:
        """Persist the local user profile."""

    def load(self, user_id: str) -> UserProfile | None:
        """Load the local user profile if it exists."""


class MemoryRepository(Protocol):
    """Define how memory records are loaded and saved."""

    def save(self, memory: MemoryRecord) -> None:
        """Persist one memory record."""

    def load(self, memory_id: str) -> MemoryRecord | None:
        """Load one memory record if it exists."""

    def list_by_session(self, session_id: str) -> list[MemoryRecord]:
        """Return stored session memory records for one session."""

    def list_by_scope(self, scope: str) -> list[MemoryRecord]:
        """Return stored memory records for one logical scope."""


class StorageProvider(Protocol):
    """Group together the repositories used by the application."""

    @property
    def sessions(self) -> SessionRepository:
        """Return the configured session repository."""

    @property
    def runs(self) -> RunRepository:
        """Return the configured run repository."""

    @property
    def messages(self) -> MessageRepository:
        """Return the configured message repository."""

    @property
    def profiles(self) -> ProfileRepository:
        """Return the configured profile repository."""

    @property
    def memories(self) -> MemoryRepository:
        """Return the configured memory repository."""
