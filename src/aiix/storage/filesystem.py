"""Filesystem-backed storage provider for the aiix prototype."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, TypeVar

from aiix.domain.models import MemoryRecord, SessionRecord, UserProfile
from aiix.storage.base import (
    MemoryRepository,
    ProfileRepository,
    SessionRepository,
)
from aiix.unit import AiixUnit

RecordType = TypeVar("RecordType")


class FilesystemLayout:
    """Manage filesystem paths for the first storage adapter.

    The root is the orchestrator's **workspace** folder. Sessions are
    self-contained (each session file carries its agents, and every agent carries
    its own messages and runs), so there are no separate agent, message, or run
    stores — only cross-session profile and memory stores sit alongside `sessions/`.
    """

    def __init__(self, root: Path) -> None:
        """Store the workspace root for all backend data files."""

        self.root = root
        self.sessions_dir = root / "sessions"
        self.profiles_dir = root / "profiles"
        self.memories_dir = root / "memories"

    def ensure_exists(self) -> None:
        """Create the directory layout if it does not already exist."""

        for path in (
            self.root,
            self.sessions_dir,
            self.profiles_dir,
            self.memories_dir,
        ):
            path.mkdir(parents=True, exist_ok=True)

    def write_json(self, path: Path, payload: dict[str, Any]) -> None:
        """Write one JSON payload to disk."""

        path.write_text(json.dumps(payload, indent=2, ensure_ascii=True), encoding="utf-8")

    def read_json(self, path: Path) -> dict[str, Any] | None:
        """Read one JSON payload from disk if the file exists."""

        if not path.exists():
            return None
        return json.loads(path.read_text(encoding="utf-8"))

    def list_json_files(self, directory: Path) -> list[Path]:
        """Return JSON files from a directory in a stable order."""

        if not directory.exists():
            return []
        return sorted(path for path in directory.iterdir() if path.suffix == ".json")

    def session_path(self, session_id: str) -> Path:
        """Return the storage path for one session record."""

        return self.sessions_dir / f"{session_id}.json"

    def profile_path(self, user_id: str) -> Path:
        """Return the storage path for one user profile."""

        return self.profiles_dir / f"{user_id}.json"

    def memory_path(self, memory_id: str) -> Path:
        """Return the storage path for one memory record."""

        return self.memories_dir / f"{memory_id}.json"


def _sort_records_by_timestamp(records: list[RecordType], attribute_name: str) -> list[RecordType]:
    """Sort records by an ISO timestamp-like attribute in ascending order."""

    return sorted(records, key=lambda record: getattr(record, attribute_name))


class FilesystemSessionRepository(SessionRepository):
    """Persist session records as one JSON file per session."""

    def __init__(self, layout: FilesystemLayout) -> None:
        """Store the shared filesystem layout helper."""

        self._layout = layout

    def save(self, session: SessionRecord) -> None:
        """Write one session record to disk."""

        self._layout.write_json(self._layout.session_path(session.session_id), session.to_dict())

    def load(self, session_id: str) -> SessionRecord | None:
        """Load one current-schema session, ignoring discarded legacy files."""

        payload = self._layout.read_json(self._layout.session_path(session_id))
        if payload is None:
            return None
        try:
            return SessionRecord.from_dict(payload)
        except (KeyError, TypeError, ValueError):
            return None

    def list_all(self) -> list[SessionRecord]:
        """Return all stored sessions ordered by update time."""

        sessions: list[SessionRecord] = []
        for path in self._layout.list_json_files(self._layout.sessions_dir):
            payload = self._layout.read_json(path)
            if payload is None:
                continue
            try:
                sessions.append(SessionRecord.from_dict(payload))
            except (KeyError, TypeError, ValueError):
                # Session schema v1 is intentionally not migrated. Keeping the
                # file untouched is safer than deleting it, but it is excluded
                # from all current session catalogs and lookups.
                continue
        return list(reversed(_sort_records_by_timestamp(sessions, "updated_at")))


class FilesystemProfileRepository(ProfileRepository):
    """Persist the local user profile as a JSON file."""

    def __init__(self, layout: FilesystemLayout) -> None:
        """Store the shared filesystem layout helper."""

        self._layout = layout

    def save(self, profile: UserProfile) -> None:
        """Write one user profile record to disk."""

        self._layout.write_json(self._layout.profile_path(profile.user_id), profile.to_dict())

    def load(self, user_id: str) -> UserProfile | None:
        """Load the user profile from disk if it exists."""

        payload = self._layout.read_json(self._layout.profile_path(user_id))
        if payload is None:
            return None
        return UserProfile.from_dict(payload)


class FilesystemMemoryRepository(MemoryRepository):
    """Persist memory records as one JSON file per memory item."""

    def __init__(self, layout: FilesystemLayout) -> None:
        """Store the shared filesystem layout helper."""

        self._layout = layout

    def save(self, memory: MemoryRecord) -> None:
        """Write one memory record to disk."""

        self._layout.write_json(self._layout.memory_path(memory.memory_id), memory.to_dict())

    def load(self, memory_id: str) -> MemoryRecord | None:
        """Load one memory record from disk if it exists."""

        payload = self._layout.read_json(self._layout.memory_path(memory_id))
        if payload is None:
            return None
        return MemoryRecord.from_dict(payload)

    def list_by_session(self, session_id: str) -> list[MemoryRecord]:
        """Return session-scoped memory records ordered by update time."""

        memories = [
            MemoryRecord.from_dict(payload)
            for path in self._layout.list_json_files(self._layout.memories_dir)
            if (payload := self._layout.read_json(path)) is not None
            and payload.get("scope") == "session"
            and payload.get("session_id") == session_id
        ]
        return list(reversed(_sort_records_by_timestamp(memories, "updated_at")))

    def list_by_scope(self, scope: str) -> list[MemoryRecord]:
        """Return memory records for one logical scope ordered by update time."""

        memories = [
            MemoryRecord.from_dict(payload)
            for path in self._layout.list_json_files(self._layout.memories_dir)
            if (payload := self._layout.read_json(path)) is not None
            and payload.get("scope") == scope
        ]
        return list(reversed(_sort_records_by_timestamp(memories, "updated_at")))


class FilesystemStorageProvider(AiixUnit):
    """Group together JSON-backed repositories for the prototype.

    The provider owns the directory layout and exposes repositories through a
    stable interface so the rest of the backend does not depend on file I/O.
    """

    def __init__(self, root: Path) -> None:
        """Create the storage layout and ready-to-use repositories."""

        super().__init__()
        self.layout = FilesystemLayout(root=root)
        self._sessions = FilesystemSessionRepository(self.layout)
        self._profiles = FilesystemProfileRepository(self.layout)
        self._memories = FilesystemMemoryRepository(self.layout)
        self.start()

    def _on_start(self) -> None:
        """Ensure the configured filesystem layout exists."""

        self.layout.ensure_exists()

    @property
    def sessions(self) -> FilesystemSessionRepository:
        """Return the configured session repository."""

        return self._sessions

    @property
    def profiles(self) -> FilesystemProfileRepository:
        """Return the configured profile repository."""

        return self._profiles

    @property
    def memories(self) -> FilesystemMemoryRepository:
        """Return the configured memory repository."""

        return self._memories
