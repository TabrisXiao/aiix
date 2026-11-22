"""`/debug.memory.show`: the shared memory file, live.

Each poll reads the memory file through the same filesystem repository the
memory service loads it with, so `memory.html` shows the five queues exactly as
the backend would see them: most recent first, against each class's configured
capacity and switch. Beside the parsed queues it reports what the parser would
drop -- items that fail validation and classes it does not know -- and who holds
the write lease, since those are what a memory bug usually comes down to.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

from aiix_interface.viewers.server import SnapshotSource

MemoryBuilder = Callable[[Path, Path | None], dict[str, Any]]

MEMORY_PAGE = "memory.html"


def build_memory_view(workspace: Path, memory_path: Path | None) -> dict[str, Any]:
    """Return `{location, exists, lease, classes, unknown_classes, raw, error}`."""

    from aiix.config.memory_settings import MemorySettings
    from aiix.domain.memory import MEMORY_CLASSES, MemoryQueues
    from aiix.orchestration.workspace import Workspace, load_core_config
    from aiix.storage.filesystem import FilesystemLayout, FilesystemMemoryRepository

    resolved_workspace = workspace.expanduser().resolve()
    # The layout constructor only computes paths; nothing is created by reading.
    layout = FilesystemLayout(root=resolved_workspace, memory_path=memory_path)
    repository = FilesystemMemoryRepository(layout)
    settings = MemorySettings.from_dict(
        load_core_config(Workspace(resolved_workspace)).get("memory")
    )
    view: dict[str, Any] = {
        "location": repository.location,
        "exists": layout.memory_path.is_file(),
        "lease": None,
        "classes": [],
        "unknown_classes": [],
        "raw": None,
        "error": None,
    }
    holder = repository.lease_holder()
    if holder is not None:
        view["lease"] = {"pid": holder[0], "session_id": holder[1]}

    queues = MemoryQueues()
    raw: Any = None
    try:
        raw = layout.read_json(layout.memory_path)
        queues = MemoryQueues.from_dict(raw if isinstance(raw, dict) else {})
    except (OSError, ValueError) as exc:
        view["error"] = f"{type(exc).__name__}: {exc}"
    if raw is not None and not isinstance(raw, dict):
        view["error"] = "The memory file is not a JSON object; it loads as empty."
    view["raw"] = raw
    raw_object = raw if isinstance(raw, dict) else {}
    view["unknown_classes"] = sorted(set(raw_object) - set(MEMORY_CLASSES))

    for name in MEMORY_CLASSES:
        items = queues.items(name)
        stored = raw_object.get(name)
        stored_count = len(stored) if isinstance(stored, list) else 0
        view["classes"].append(
            {
                "name": name,
                "enabled": settings.enabled(name),
                "capacity": settings.capacity(name),
                "items": [{"key": item.key(), "fields": item.to_dict()} for item in items],
                # Malformed or duplicate entries the loader skips.
                "skipped": max(stored_count - len(items), 0),
            }
        )
    return view


class MemorySnapshotSource(SnapshotSource):
    """Build the memory view for one workspace's memory file."""

    def __init__(
        self,
        workspace: Path,
        memory_path: Path | None = None,
        builder: MemoryBuilder = build_memory_view,
    ) -> None:
        super().__init__()
        self._workspace = workspace
        self._memory_path = memory_path
        self._builder = builder

    def build(self) -> dict[str, Any]:
        return self._builder(self._workspace, self._memory_path)
