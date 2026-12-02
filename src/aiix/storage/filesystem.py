"""Filesystem-backed storage provider for the aiix prototype."""

from __future__ import annotations

import json
import os
import re
import threading
import time
from pathlib import Path
from typing import Any, Iterator, TypeVar

from aiix.domain.memory import MemoryQueues
from aiix.domain.models import RuntimeRecord, SessionRecord, UserProfile
from aiix.storage.base import (
    MemoryRepository,
    ProfileRepository,
    RuntimeRepository,
    SessionRepository,
)
from aiix.unit import AiixUnit

RecordType = TypeVar("RecordType")

_SESSION_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,191}$")
_MONITOR_ENTRY_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,191}$")
_MONITOR_KINDS = ("runtime", "job")


def resolve_memory_path(path: str | Path) -> Path:
    """Resolve a user-supplied memory location to the memory file it names.

    A directory, or a path without a `.json` suffix, names the `memory.json` inside
    it, so a folder can hold one portable memory set.
    """

    resolved = Path(path).expanduser().resolve()
    if resolved.is_dir() or resolved.suffix.lower() != ".json":
        return resolved / "memory.json"
    return resolved


class FilesystemLayout:
    """Manage filesystem paths for the first storage adapter.

    The root is the orchestrator's **workspace** folder. Sessions are
    self-contained (each session file carries its agents, and every agent carries
    its own messages), so there are no separate agent or message
    stores — only the cross-session profile store and memory file sit alongside
    `sessions/`. The memory file defaults to `memory.json` in the workspace but may
    be any file the user loads.
    """

    def __init__(self, root: Path, memory_path: Path | None = None) -> None:
        """Store the workspace root for all backend data files."""

        self.root = root
        self.sessions_dir = root / "sessions"
        self.profiles_dir = root / "profiles"
        self.memory_path = resolve_memory_path(memory_path) if memory_path else root / "memory.json"
        self.runtimes_dir = root / "runtimes"
        # Reserved only for work that belongs to no session. Session-owned
        # artifacts live beside their session record under
        # ``sessions/<session_id>/temp``.
        self.temp_dir = root / "temp"
        # The monitor list: one small entry per piece of background work that was
        # started and is not settled yet. Startup reads only this folder to find
        # what an earlier process left unfinished, never the records or spools.
        self.monitor_dir = root / "monitor"
        self.dev_act_records_dir = root / "dev_act_records"
        self.module_data_dir = root / "module_data"

    def ensure_exists(self) -> None:
        """Create the directory layout if it does not already exist."""

        for path in (
            self.root,
            self.sessions_dir,
            self.profiles_dir,
            self.memory_path.parent,
            self.runtimes_dir,
            self.temp_dir,
            self.monitor_dir,
            self.dev_act_records_dir,
            self.module_data_dir,
        ):
            path.mkdir(parents=True, exist_ok=True)

    def write_json(self, path: Path, payload: dict[str, Any]) -> None:
        """Atomically replace one JSON payload on disk.

        Session and runtime workers may read while another worker persists an
        update. Writing directly to the destination exposes a truncate-to-empty
        window; a sibling reader then sees invalid JSON. A same-directory
        temporary plus ``os.replace`` keeps every visible version complete.
        """

        temporary = path.with_name(
            f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp"
        )
        with temporary.open("w", encoding="utf-8", newline="\n") as handle:
            json.dump(payload, handle, indent=2, ensure_ascii=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        for attempt in range(20):
            try:
                os.replace(temporary, path)
                return
            except PermissionError:
                if attempt == 19:
                    raise
                time.sleep(0.02)

    def read_json(self, path: Path) -> dict[str, Any] | None:
        """Read one JSON payload from disk if the file exists.

        Retries `PermissionError` for the same reason `write_json` does, from the other
        side of the same race. On Windows a file cannot be opened while `os.replace` is
        swapping it, so a reader that happens to arrive mid-swap is denied — not because
        anything is wrong, but because the write is momentarily in progress. The writer
        already backs off and retries; a reader that does not simply fails, which is
        what surfaced as intermittent "contention" in `test_interface_input`.

        The bound matches `write_json`'s: a denial that outlasts it is a real
        permission problem and should be raised, not waited on.
        """

        if not path.exists():
            return None
        for attempt in range(20):
            try:
                return json.loads(path.read_text(encoding="utf-8"))
            except PermissionError:
                if attempt == 19:
                    raise
                time.sleep(0.02)
            except FileNotFoundError:
                # The path existed a moment ago; a concurrent replace can make the
                # window between `exists()` and the open observable.
                return None
        return None

    def list_json_files(self, directory: Path) -> list[Path]:
        """Return JSON files from a directory in a stable order."""

        if not directory.exists():
            return []
        return sorted(path for path in directory.iterdir() if path.suffix == ".json")

    def monitor_entry_path(self, kind: str, entry_id: str) -> Path:
        """Return one monitor-list entry: `<kind>.<id>.json` in the monitor folder."""

        if kind not in _MONITOR_KINDS or not _MONITOR_ENTRY_ID.fullmatch(entry_id):
            raise ValueError(f"Invalid monitor entry: {kind}.{entry_id}")
        return self.monitor_dir / f"{kind}.{entry_id}.json"

    def list_monitor_entries(self, kind: str) -> list[tuple[str, Path]]:
        """Return `(id, path)` for every entry of one kind, in a stable order."""

        if kind not in _MONITOR_KINDS:
            raise ValueError(f"Unknown monitor entry kind: {kind}")
        if not self.monitor_dir.is_dir():
            return []
        prefix = f"{kind}."
        entries: list[tuple[str, Path]] = []
        for path in sorted(self.monitor_dir.glob(f"{prefix}*.json")):
            entry_id = path.name[len(prefix) : -len(".json")]
            if _MONITOR_ENTRY_ID.fullmatch(entry_id):
                entries.append((entry_id, path))
        return entries

    def monitor_seeded(self, kind: str) -> bool:
        """Return whether one kind's entries were built from the full store once."""

        return (self.monitor_dir / f".seeded.{kind}").exists()

    def mark_monitor_seeded(self, kind: str) -> None:
        """Record that one kind's entries now cover everything stored before them."""

        self.monitor_dir.mkdir(parents=True, exist_ok=True)
        (self.monitor_dir / f".seeded.{kind}").write_text("1", encoding="utf-8")

    def session_path(self, session_id: str) -> Path:
        """Return the storage path for one session record."""

        return self.session_dir(session_id) / "session.json"

    def session_dir(self, session_id: str) -> Path:
        """Return one validated session-owned directory."""

        if not _SESSION_ID.fullmatch(session_id):
            raise ValueError("Invalid session ID.")
        path = (self.sessions_dir / session_id).resolve()
        if path.parent != self.sessions_dir.resolve():
            raise ValueError("Session path escapes the session store.")
        return path

    def session_temp_dir(self, session_id: str) -> Path:
        """Return the flat temporary-artifact root owned by one session."""

        return self.session_dir(session_id) / "temp"

    def temp_artifact_root(self, session_id: str | None) -> Path:
        """Return the flat artifact root for session-owned or system work."""

        return self.session_temp_dir(session_id) if session_id else self.temp_dir

    def iter_temp_artifact_roots(self) -> Iterator[Path]:
        """Yield the global and every current session's flat temp root."""

        yield self.temp_dir
        if not self.sessions_dir.exists():
            return
        for session_dir in sorted(self.sessions_dir.iterdir()):
            if session_dir.is_dir() and not session_dir.is_symlink():
                yield session_dir / "temp"

    def list_session_paths(self) -> list[Path]:
        """Return current-layout session records in a stable order."""

        if not self.sessions_dir.exists():
            return []
        return sorted(
            path / "session.json"
            for path in self.sessions_dir.iterdir()
            if path.is_dir()
            and not path.is_symlink()
            and (path / "session.json").is_file()
        )

    def profile_path(self, user_id: str) -> Path:
        """Return the storage path for one user profile."""

        return self.profiles_dir / f"{user_id}.json"

    def runtime_path(self, runtime_id: str) -> Path:
        """Return the storage path for one runtime lifecycle record."""

        return self.runtimes_dir / f"{runtime_id}.json"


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

        session_dir = self._layout.session_dir(session.session_id)
        session_dir.mkdir(parents=False, exist_ok=True)
        self._layout.write_json(
            self._layout.session_path(session.session_id),
            session.to_dict(),
        )

    def load(self, session_id: str) -> SessionRecord | None:
        """Load one current-schema session, ignoring unsupported files."""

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
        for path in self._layout.list_session_paths():
            payload = self._layout.read_json(path)
            if payload is None:
                continue
            try:
                sessions.append(SessionRecord.from_dict(payload))
            except (KeyError, TypeError, ValueError):
                # Unsupported files remain untouched but are excluded from all
                # current session catalogs and lookups.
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
    """Persist the five memory queues in one portable JSON file.

    The file maps each non-empty class to its queue, most recent first, for
    example `{"behavior": [{"text": "..."}], "terms": [...]}`. A missing file is an
    empty store.

    Write access is an exclusive lease recorded beside the file in
    `<memory file>.lock` as `{"pid": ..., "session_id": ...}`. Another process
    holding a live lease leaves this process read-only; a lease whose process has
    exited is stale and is taken over. Within one process the lease moves to the
    session that claims it last.
    """

    def __init__(self, layout: FilesystemLayout) -> None:
        """Store the shared filesystem layout helper."""

        self._layout = layout

    @property
    def location(self) -> str:
        """Return the path of the loaded memory file."""

        return str(self._layout.memory_path)

    @property
    def _lock_path(self) -> Path:
        return self._layout.memory_path.with_name(self._layout.memory_path.name + ".lock")

    def load(self) -> MemoryQueues:
        """Return every valid memory item, by class."""

        payload = self._layout.read_json(self._layout.memory_path)
        return MemoryQueues.from_dict(payload or {})

    def save(self, queues: MemoryQueues) -> None:
        """Atomically replace the memory file."""

        self._layout.memory_path.parent.mkdir(parents=True, exist_ok=True)
        self._layout.write_json(self._layout.memory_path, queues.to_dict())

    def lease_holder(self) -> tuple[int, str] | None:
        """Return the live `(pid, session_id)` holding the write lease, if any."""

        from aiix.runtime.shell_job_store import process_exists

        payload = self._layout.read_json(self._lock_path)
        if not payload:
            return None
        try:
            pid = int(payload["pid"])
            session_id = str(payload["session_id"])
        except (KeyError, TypeError, ValueError):
            return None
        if pid != os.getpid() and not process_exists(pid):
            return None
        return pid, session_id

    def acquire_lease(self, session_id: str) -> str | None:
        """Take the write lease for `session_id`; return the blocking holder, if any.

        Returns `None` on success. When another live process holds the lease, the
        lease is left alone and that holder's session id is returned.
        """

        holder = self.lease_holder()
        if holder is not None and holder[0] != os.getpid():
            return holder[1]
        record = {"pid": os.getpid(), "session_id": session_id}
        self._lock_path.parent.mkdir(parents=True, exist_ok=True)
        if holder is None and not self._lock_path.exists():
            try:
                descriptor = os.open(
                    self._lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY
                )
            except FileExistsError:
                # Another process created it between the check and the open.
                return self.acquire_lease(session_id)
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                json.dump(record, handle)
            return None
        self._layout.write_json(self._lock_path, record)
        return None

    def release_lease(self, session_id: str | None = None) -> None:
        """Drop this process's lease, optionally only when `session_id` holds it."""

        holder = self.lease_holder()
        if holder is None or holder[0] != os.getpid():
            return
        if session_id is not None and holder[1] != session_id:
            return
        try:
            self._lock_path.unlink()
        except FileNotFoundError:
            pass


class FilesystemRuntimeRepository(RuntimeRepository):
    """Persist one lifecycle-only JSON record per runtime object."""

    _TERMINAL_STATUSES = {"lost"}

    def __init__(self, layout: FilesystemLayout) -> None:
        """Store the shared filesystem layout helper."""

        self._layout = layout
        self._lock = threading.RLock()

    def save(self, runtime: RuntimeRecord) -> None:
        """Create or replace one runtime record and keep its monitor entry true.

        A nonterminal record has an entry in the monitor list and a terminal one has
        none, so `list_active` reads only those entries instead of every record.
        """

        with self._lock:
            self._layout.write_json(
                self._layout.runtime_path(runtime.runtime_id),
                runtime.to_dict(),
            )
            self._sync_entry(runtime)

    def _sync_entry(self, record: RuntimeRecord) -> None:
        """Add or remove one record's monitor entry to match its status."""

        path = self._layout.monitor_entry_path("runtime", record.runtime_id)
        if record.status in self._TERMINAL_STATUSES:
            path.unlink(missing_ok=True)
        elif not path.exists():
            self._layout.write_json(
                path,
                {
                    "runtime_id": record.runtime_id,
                    "runtime_kind": record.runtime_kind,
                    "session_id": record.session_id,
                },
            )

    def _ensure_seeded(self) -> None:
        """Build entries from every stored record once, for records made before them."""

        if self._layout.monitor_seeded("runtime"):
            return
        for path in self._layout.list_json_files(self._layout.runtimes_dir):
            payload = self._layout.read_json(path)
            record = self._load_payload(payload) if payload is not None else None
            if record is not None:
                self._sync_entry(record)
        self._layout.mark_monitor_seeded("runtime")

    def load(self, runtime_id: str) -> RuntimeRecord | None:
        """Load one runtime record if it exists and is valid."""

        with self._lock:
            payload = self._layout.read_json(self._layout.runtime_path(runtime_id))
        if payload is None:
            return None
        try:
            return RuntimeRecord.from_dict(payload)
        except (KeyError, TypeError, ValueError):
            return None

    def list_by_session(self, session_id: str) -> list[RuntimeRecord]:
        """Return runtime records for one session ordered by update time."""

        with self._lock:
            records = [
                record
                for path in self._layout.list_json_files(self._layout.runtimes_dir)
                if (payload := self._layout.read_json(path)) is not None
                if (record := self._load_payload(payload)) is not None
                and record.session_id == session_id
            ]
        return list(reversed(_sort_records_by_timestamp(records, "updated_at")))

    def list_active(self) -> list[RuntimeRecord]:
        """Return every nonterminal runtime record, reading only its monitor entries.

        An entry whose record is gone or already terminal is stale (a crash between
        the two writes) and is removed here.
        """

        with self._lock:
            self._ensure_seeded()
            records: list[RuntimeRecord] = []
            for runtime_id, entry_path in self._layout.list_monitor_entries("runtime"):
                payload = self._layout.read_json(self._layout.runtime_path(runtime_id))
                record = self._load_payload(payload) if payload is not None else None
                if record is None or record.status in self._TERMINAL_STATUSES:
                    entry_path.unlink(missing_ok=True)
                    continue
                records.append(record)
        return list(reversed(_sort_records_by_timestamp(records, "updated_at")))

    def list_all(self) -> list[RuntimeRecord]:
        """Return every valid runtime record ordered by update time."""

        with self._lock:
            records = [
                record
                for path in self._layout.list_json_files(self._layout.runtimes_dir)
                if (payload := self._layout.read_json(path)) is not None
                if (record := self._load_payload(payload)) is not None
            ]
        return list(reversed(_sort_records_by_timestamp(records, "updated_at")))

    def delete_terminal(self, runtime_id: str) -> bool:
        """Delete a still-terminal record without allowing a path escape."""

        path = self._layout.runtime_path(runtime_id).resolve()
        root = self._layout.runtimes_dir.resolve()
        if path.parent != root:
            raise ValueError(f"Runtime ID escapes the runtime store: {runtime_id}")
        with self._lock:
            payload = self._layout.read_json(path)
            record = self._load_payload(payload) if payload is not None else None
            if record is None or record.status not in self._TERMINAL_STATUSES:
                return False
            try:
                path.unlink()
            except FileNotFoundError:
                return False
            self._layout.monitor_entry_path("runtime", runtime_id).unlink(
                missing_ok=True
            )
            return True

    @staticmethod
    def _load_payload(payload: dict[str, Any]) -> RuntimeRecord | None:
        """Decode one record while leaving corrupt files untouched."""

        try:
            return RuntimeRecord.from_dict(payload)
        except (KeyError, TypeError, ValueError):
            return None

class FilesystemStorageProvider(AiixUnit):
    """Group together JSON-backed repositories for the prototype.

    The provider owns the directory layout and exposes repositories through a
    stable interface so the rest of the backend does not depend on file I/O.
    """

    def __init__(self, root: Path, memory_path: Path | None = None) -> None:
        """Create the storage layout and ready-to-use repositories."""

        super().__init__()
        self.layout = FilesystemLayout(root=root, memory_path=memory_path)
        self._sessions = FilesystemSessionRepository(self.layout)
        self._profiles = FilesystemProfileRepository(self.layout)
        self._memories = FilesystemMemoryRepository(self.layout)
        self._runtimes = FilesystemRuntimeRepository(self.layout)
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

    @property
    def runtimes(self) -> FilesystemRuntimeRepository:
        """Return the lifecycle-only runtime repository."""

        return self._runtimes
