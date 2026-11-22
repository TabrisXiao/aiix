"""Librarian desks: private scratch workspaces inside the module data directory.

Each librarian gets `desk/<runtime_id>/` as its agent workspace, so its shell
commands, `apply_patch` calls, and checkouts land there instead of the session
workspace. `owner.json` names the owning process and agent. The end hook removes a
desk, unless the librarian yielded detached jobs to its parent: then the desk is
kept, its `owner.json` lists the jobs, and a later sweep removes it once none of
them is still queued or running. `start()` and every librarian end sweep desks
whose owner is gone.

A desk is a default location and a rule, not a sandbox. The shell guard refuses
commands that run inside the library outside the caller's own desk, or that name
the library's internal files; it cannot parse every path a command reaches.
"""

from __future__ import annotations

import os
import re
import shutil
import threading
from pathlib import Path
from typing import Any, Callable

from aiix.domain.protocol import utc_now_iso

from .model import LibraryError
from .store import LibraryStore, _is_within, _read_json, _write_json

DEFAULT_DESK_MAX_BYTES = 1024 * 1024 * 1024
OWNER_FILE = "owner.json"
_RUNTIME_ID = re.compile(r"^[A-Za-z0-9_.-]{1,128}$")
# Library files the shell must never name; the library changes only via tools.
_GUARDED_NAMES = (
    "docs",
    "trash",
    "staging",
    "memory.json",
    "catalog.json",
    "library.json",
    "library.lock",
    "vectors.json",
)


class DeskManager:
    """Create, release, sweep, measure, and guard librarian desks."""

    def __init__(
        self,
        store: LibraryStore,
        settings: dict[str, Any] | None = None,
        *,
        shell_job_active: Callable[[str], bool | None] | None = None,
    ) -> None:
        settings = dict(settings or {})
        self.store = store
        self.root = store.desk_root
        try:
            self.max_bytes = int(settings.get("desk_max_bytes", DEFAULT_DESK_MAX_BYTES))
        except (TypeError, ValueError) as exc:
            raise LibraryError("xlibrary desk_max_bytes must be an integer.") from exc
        if self.max_bytes < 1:
            raise LibraryError("xlibrary desk_max_bytes must be at least 1.")
        self._shell_job_active = shell_job_active or (lambda _signature: None)
        self._lock = threading.RLock()
        # Desks of librarians this process created and has not released yet.
        self._live: set[str] = set()
        self._on_release: list[Callable[[str], None]] = []

    # -- lifecycle --------------------------------------------------------------

    def start(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        self.sweep()

    def stop(self) -> None:
        return None

    def last_error(self) -> str | None:
        return None

    def on_release(self, callback: Callable[[str], None]) -> None:
        """Call `callback(runtime_id)` whenever a librarian's desk is released."""

        self._on_release.append(callback)

    # -- area hooks ---------------------------------------------------------------

    def create(self, context: Any) -> Path:
        """Area workspace hook: create and return one librarian's desk."""

        runtime_id = str(context.runtime_id)
        if not _RUNTIME_ID.fullmatch(runtime_id):
            raise LibraryError(f"Unusable runtime id for a desk: {runtime_id!r}")
        desk = self.root / runtime_id
        with self._lock:
            desk.mkdir(parents=True, exist_ok=True)
            _write_json(
                desk / OWNER_FILE,
                {
                    "pid": os.getpid(),
                    "runtime_id": runtime_id,
                    "session_id": str(context.session_id),
                    "parent_runtime_id": str(context.parent_runtime_id),
                    "session_workspace": str(context.session_workspace),
                    "created_at": utc_now_iso(),
                },
            )
            self._live.add(runtime_id)
        return desk

    def release(self, context: Any, end_state: str) -> None:
        """Area end hook: remove the desk, or keep it for jobs handed to the parent."""

        runtime_id = str(context.runtime_id)
        handoffs = [str(item) for item in getattr(context, "handoff_job_signatures", ()) or ()]
        desk = self.root / runtime_id
        with self._lock:
            self._live.discard(runtime_id)
            if handoffs and desk.is_dir():
                owner = self.owner(runtime_id) or {}
                owner.update({"ended": end_state, "handoff_job_signatures": handoffs})
                _write_json(desk / OWNER_FILE, owner)
            else:
                _remove_tree(desk)
        for callback in list(self._on_release):
            try:
                callback(runtime_id)
            except Exception:  # noqa: BLE001
                pass
        self.sweep()

    # -- queries ----------------------------------------------------------------

    def owner(self, runtime_id: str) -> dict[str, Any] | None:
        if not _RUNTIME_ID.fullmatch(str(runtime_id)):
            return None
        payload = _read_json(self.root / runtime_id / OWNER_FILE)
        return payload if isinstance(payload, dict) else None

    def desk_of(self, path: Path) -> Path | None:
        """Return the desk folder that contains `path`, if any."""

        resolved = Path(path).expanduser().resolve()
        root = self.root.resolve()
        if root not in resolved.parents:
            return None
        relative = resolved.relative_to(root)
        return root / relative.parts[0]

    def size(self, desk: Path) -> int:
        """Return the bytes of the librarian's files on a desk (not `owner.json`)."""

        total = 0
        for current, _dirs, files in os.walk(desk):
            for name in files:
                if name == OWNER_FILE and Path(current) == desk:
                    continue
                try:
                    total += (Path(current) / name).lstat().st_size
                except OSError:
                    continue
        return total

    def require_import_room(self, source: Path) -> None:
        """Refuse an import from a desk that is over its size cap."""

        desk = self.desk_of(source)
        if desk is None:
            return
        used = self.size(desk)
        if used > self.max_bytes:
            raise LibraryError(
                f"Your desk holds {used} bytes, over its {self.max_bytes}-byte cap. "
                "Delete intermediate files on the desk, then import again."
            )

    # -- sweep ------------------------------------------------------------------

    def sweep(self) -> list[str]:
        """Remove desks whose owner is gone; return the removed runtime ids."""

        from aiix.runtime.shell_job_store import process_exists

        removed: list[str] = []
        if not self.root.is_dir():
            return removed
        with self._lock:
            for desk in sorted(self.root.iterdir()):
                if desk.is_symlink() or not desk.is_dir():
                    continue
                if desk.name in self._live:
                    continue
                owner = _read_json(desk / OWNER_FILE)
                if isinstance(owner, dict):
                    handoffs = owner.get("handoff_job_signatures") or []
                    if handoffs:
                        # Keep while any handed-off job may still use it.
                        if any(self._shell_job_active(str(item)) is not False for item in handoffs):
                            continue
                    else:
                        try:
                            pid = int(owner.get("pid"))
                        except (TypeError, ValueError):
                            pid = 0
                        if pid and pid != os.getpid() and process_exists(pid):
                            continue  # another live AIIX process's librarian
                _remove_tree(desk)
                removed.append(desk.name)
        return removed

    # -- shell guard --------------------------------------------------------------

    def guard(self, context: Any) -> str | None:
        """Refuse a librarian shell command aimed at the library outside its desk."""

        own_desk = Path(str(context.workspace)).resolve()
        working = Path(context.working_directory).resolve()
        library = self.store.root.resolve()
        desks = self.root.resolve()
        inside_own = working == own_desk or own_desk in working.parents
        if not inside_own and (_is_within(working, library) or _is_within(working, desks)):
            return (
                "Shell commands run on your own desk only. The library changes through "
                "the xlibrary_* tools; check a document out to your desk to work on it."
            )
        text = _fold(str(context.command))
        for name in _GUARDED_NAMES:
            guarded = _fold(str(library / name))
            if guarded in text:
                return (
                    f"The command names the library's internal {name}; library files "
                    "change and are read only through the xlibrary_* tools."
                )
        return None


def _fold(text: str) -> str:
    text = text.replace("\\", "/")
    return text.lower() if os.name == "nt" else text


def _remove_tree(path: Path) -> None:
    if path.is_symlink():
        try:
            path.unlink()
        except OSError:
            pass
        return
    if path.is_dir():
        shutil.rmtree(path, ignore_errors=True)


__all__ = ["DEFAULT_DESK_MAX_BYTES", "DeskManager", "OWNER_FILE"]
