"""Storage contracts for the aiix prototype."""

from __future__ import annotations

from typing import Protocol

from aiix.domain.memory import MemoryQueues
from aiix.domain.models import RuntimeRecord, SessionRecord, UserProfile


class SessionRepository(Protocol):
    """Define how session records are loaded and saved."""

    def save(self, session: SessionRecord) -> None:
        """Persist one session record."""

    def load(self, session_id: str) -> SessionRecord | None:
        """Load one session record if it exists."""

    def list_all(self) -> list[SessionRecord]:
        """Return every stored session record."""


class ProfileRepository(Protocol):
    """Define how the single local user profile is loaded and saved."""

    def save(self, profile: UserProfile) -> None:
        """Persist the local user profile."""

    def load(self, user_id: str) -> UserProfile | None:
        """Load the local user profile if it exists."""


class MemoryRepository(Protocol):
    """Define how the loaded memory file is read, replaced, and leased.

    One file holds the five memory queues, shared by all sessions. Exactly one
    session at a time holds the write lease; every other session reads only.
    Callers hold their own lock across each read-modify-write.
    """

    @property
    def location(self) -> str:
        """Return a human-readable location of the loaded memory store."""

    def load(self) -> MemoryQueues:
        """Return every memory queue."""

    def save(self, queues: MemoryQueues) -> None:
        """Replace the stored memory queues."""

    def lease_holder(self) -> tuple[int, str] | None:
        """Return the live `(pid, session_id)` holding the write lease, if any."""

    def acquire_lease(self, session_id: str) -> str | None:
        """Take the write lease; return the blocking holder's session id, if any."""

    def release_lease(self, session_id: str | None = None) -> None:
        """Release this process's write lease."""


class RuntimeRepository(Protocol):
    """Persist lifecycle-only runtime records."""

    def save(self, runtime: RuntimeRecord) -> None:
        """Create or replace one runtime lifecycle record."""

    def load(self, runtime_id: str) -> RuntimeRecord | None:
        """Load one runtime lifecycle record if it exists."""

    def list_by_session(self, session_id: str) -> list[RuntimeRecord]:
        """Return every runtime lifecycle record for one session."""

    def list_active(self) -> list[RuntimeRecord]:
        """Return runtime records whose lifecycle state is nonterminal."""

    def list_all(self) -> list[RuntimeRecord]:
        """Return every valid runtime lifecycle record."""

    def delete_terminal(self, runtime_id: str) -> bool:
        """Delete one record only when it is still terminal."""


class StorageProvider(Protocol):
    """Group together the repositories used by the application."""

    def start(self) -> None:
        """Initialize storage."""

    def stop(self) -> None:
        """Release storage."""

    def reset(self) -> None:
        """Restart storage."""

    @property
    def sessions(self) -> SessionRepository:
        """Return the configured session repository.

        Sessions are self-contained: each record carries its agents and their
        message histories, so there are no separate agent or message repositories.
        """

    @property
    def profiles(self) -> ProfileRepository:
        """Return the configured profile repository."""

    @property
    def memories(self) -> MemoryRepository:
        """Return the configured memory repository."""

    @property
    def runtimes(self) -> RuntimeRepository:
        """Return the lifecycle-only runtime repository."""
