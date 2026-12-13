"""Read-only projection of the active module's memory file."""
from collections import deque
from pathlib import Path
from threading import Lock

from modules.memory.search import identifier
from typing import Any


_recent = deque(maxlen=100)
_edits = deque(maxlen=100)
_lock = Lock()


def record_selection(location, path, items, *, timed_out=False):
    """Keep bounded selection metadata only, separate from durable queues."""
    with _lock:
        _recent.append((location, {
            "path": path,
            "ids": [identifier(item) for item in items],
            "scope": "matched" if any(i.memory_class == "system" for i in items) else "n/a",
            "filing_timeout": timed_out,
        }))


def record_edit(location, action, old_items, new_item):
    """Keep the old text of every replaced or dropped item, so a wrong edit can be reversed."""
    with _lock:
        _edits.append((location, {
            "action": action,
            "old": [{"id": identifier(item), "class": item.memory_class, "fields": item.to_dict()}
                    for item in old_items],
            "new": None if new_item is None else {
                "id": identifier(new_item), "class": new_item.memory_class, "fields": new_item.to_dict()},
        }))


def build_memory_view(workspace: Path, memory_path: Path | None) -> dict[str, Any]:
    """Return `{location, exists, lease, classes, unknown_classes, raw, error}`."""

    from modules.memory.settings import MemorySettings
    from modules.memory.records import MEMORY_CLASSES, MemoryQueues
    from aiix.orchestration.workspace import Workspace, load_core_config
    from modules.memory.repository import MemoryLayout, FilesystemMemoryRepository, environment_scope

    resolved_workspace = workspace.expanduser().resolve()
    # The layout constructor only computes paths; nothing is created by reading.
    layout = MemoryLayout(root=resolved_workspace, memory_path=memory_path)
    repository = FilesystemMemoryRepository(layout)
    settings = MemorySettings.from_dict(
        load_core_config(Workspace(resolved_workspace))["modules"]["memory"]["settings"]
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
    with _lock:
        view["selections"] = [row for file, row in _recent if file == repository.location][-10:]
        view["edits"] = [row for file, row in _edits if file == repository.location][-20:]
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

    scope = environment_scope(create=False)

    def project(item):
        row = {"key": item.key(), "id": identifier(item), "fields": item.to_dict()}
        stamps = queues.dates.get((item.memory_class, item.key()))
        if stamps is not None:
            row.update(stamps, importance=queues.importance(item))
        if item.memory_class == "system":
            row.update(scope=dict(item.scope), applies_here=bool(scope and scope == item.scope))
        return row

    for name in MEMORY_CLASSES:
        items = queues.items(name)
        stored = raw_object.get(name)
        stored_count = len(stored) if isinstance(stored, list) else 0
        view["classes"].append(
            {
                "name": name,
                "enabled": settings.enabled(name),
                "capacity": settings.capacity(name),
                "items": [project(item) for item in items],
                # Malformed or duplicate entries the loader skips.
                "skipped": max(stored_count - len(items), 0),
            }
        )
    return view
