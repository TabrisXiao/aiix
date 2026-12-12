"""Portable queue file and exclusive write lease."""

from __future__ import annotations

import hashlib
import json
import re
import secrets
import tempfile
import os
from pathlib import Path
from typing import Protocol

from aiix.storage.filesystem import FilesystemLayout
from modules.memory.records import MemoryQueues


def environment_scope(*, create: bool) -> tuple[tuple[str, str], ...]:
    """Read a per-user machine identity independently of any portable queues."""
    from aiix.runtime.runtime_environment import detect_shell_hint

    try:
        if os.name == "nt":
            root = Path(os.environ["LOCALAPPDATA"])
        else:
            root = Path(os.getenv("XDG_STATE_HOME") or Path.home() / ".local/state")
        if not root.is_absolute():
            return ()
        path = root / "aiix" / "host-id"
        if create and not path.exists():
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            # Publish a complete file without replacing a concurrent winner.
            with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
                tmp.write(secrets.token_hex(16).encode("ascii"))
            try:
                os.link(tmp.name, path)
            except FileExistsError:
                pass
            finally:
                Path(tmp.name).unlink(missing_ok=True)
        host = path.read_text(encoding="ascii").strip()
        shell = detect_shell_hint()
        if not re.fullmatch("[0-9a-f]{32}", host) or not shell:
            return ()
        values = {"host": host, "shell": shell}
        for key in ("WSL_DISTRO_NAME", "VIRTUAL_ENV", "CONDA_PREFIX", "container"):
            if os.getenv(key):
                values[key] = hashlib.sha256(os.environ[key].encode()).hexdigest()[:20]
        return tuple(sorted(values.items()))
    except (KeyError, OSError, UnicodeError, RuntimeError):
        return ()


def resolve_memory_path(path: str | Path) -> Path:
    """Resolve a user-supplied memory location to the memory file it names.

    A directory, or a path without a `.json` suffix, names the `memory.json` inside
    it, so a folder can hold one portable memory set.
    """

    resolved = Path(path).expanduser().resolve()
    if resolved.is_dir() or resolved.suffix.lower() != ".json":
        return resolved / "memory.json"
    return resolved


class MemoryLayout(FilesystemLayout):
    def __init__(self, root: Path, memory_path: Path | None = None) -> None:
        super().__init__(root)
        self.memory_path = resolve_memory_path(memory_path) if memory_path else root / "memory.json"


class MemoryRepository(Protocol):
    """Define how the loaded memory file is read, replaced, and leased.

    One file holds the memory queues, shared by all sessions. Exactly one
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


class FilesystemMemoryRepository(MemoryRepository):
    """Persist the memory queues in one portable JSON file.

    The file maps each non-empty class to its queue, most recent first, for
    example `{"behavior": [{"text": "..."}], "terms": [...]}`. A missing file is an
    empty store.

    Write access is an exclusive lease recorded beside the file in
    `<memory file>.lock` as `{"pid": ..., "session_id": ...}`. Another process
    holding a live lease leaves this process read-only; a lease whose process has
    exited is stale and is taken over. Within one process the lease moves to the
    session that claims it last.
    """

    def __init__(self, layout: MemoryLayout) -> None:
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
