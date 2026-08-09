"""Storage contracts for the aiix prototype."""

from __future__ import annotations

from typing import Protocol

from aiix.domain.models import MemoryRecord, SessionRecord, UserProfile
from aiix.unit import UnitStatus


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

    def check_status(self) -> UnitStatus:
        """Return storage health."""

    def start(self) -> UnitStatus:
        """Initialize storage."""

    def stop(self) -> UnitStatus:
        """Release storage."""

    def reset(self) -> UnitStatus:
        """Restart storage."""

    @property
    def sessions(self) -> SessionRepository:
        """Return the configured session repository.

        Sessions are self-contained: each record carries its agents and their
        message/run histories, so there are no separate agent, message, or run
        repositories.
        """

    @property
    def profiles(self) -> ProfileRepository:
        """Return the configured profile repository."""

    @property
    def memories(self) -> MemoryRepository:
        """Return the configured memory repository."""
