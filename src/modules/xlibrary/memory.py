"""Library memory: what the library knows about itself, kept in its own folder.

Three most-recent-first queues with the same sliding-window rules as user memory
(`aiix.domain.memory`): a new item goes on top, an item with the same key replaces
the old one, and a full queue drops its oldest item. Only the librarian writes, with
`xlibrary_memory_note`, under the store lock and the library's write lease.

    conventions  how the library is organized       key: rule
    preferences  the user's filing instructions     key: text
    lessons      what earlier filing work taught    key: situation

The file is `memory.json` in the library root, so it travels with the library.
It is read fresh for every librarian, since another workspace may share the root.
"""

from __future__ import annotations

from typing import Any

from aiix.domain.protocol import utc_now_iso

from .model import LibraryError
from .store import LibraryStore, _read_json, _refuse_secret, _write_json

MEMORY_SCHEMA_VERSION = 1
CONVENTIONS = "conventions"
PREFERENCES = "preferences"
LESSONS = "lessons"
MEMORY_CLASSES = (CONVENTIONS, PREFERENCES, LESSONS)
# Class -> (key field, other fields).
FIELDS: dict[str, tuple[str, tuple[str, ...]]] = {
    CONVENTIONS: ("rule", ()),
    PREFERENCES: ("text", ()),
    LESSONS: ("situation", ("lesson",)),
}
DEFAULT_CAPACITY = {CONVENTIONS: 40, PREFERENCES: 30, LESSONS: 50}
MAX_FIELD_CHARS = 400


class LibraryMemory:
    """Read and write the library's own memory file."""

    def __init__(self, store: LibraryStore, settings: dict[str, Any] | None = None) -> None:
        self.store = store
        configured = (settings or {}).get("memory") or {}
        if not isinstance(configured, dict):
            raise LibraryError("xlibrary memory settings must be an object.")
        self.capacity: dict[str, int] = {}
        for name in MEMORY_CLASSES:
            entry = configured.get(name) or {}
            value = entry.get("capacity", DEFAULT_CAPACITY[name]) if isinstance(entry, dict) else entry
            try:
                capacity = int(value)
            except (TypeError, ValueError) as exc:
                raise LibraryError(f"xlibrary memory.{name}.capacity must be an integer.") from exc
            if capacity < 1:
                raise LibraryError(f"xlibrary memory.{name}.capacity must be at least 1.")
            self.capacity[name] = capacity

    @property
    def path(self):
        return self.store.root / "memory.json"

    # -- reads ------------------------------------------------------------------

    def load(self) -> dict[str, list[dict[str, str]]]:
        """Return every valid item per class, most recent first."""

        payload = _read_json(self.path)
        queues: dict[str, list[dict[str, str]]] = {name: [] for name in MEMORY_CLASSES}
        if not isinstance(payload, dict):
            return queues
        for name in MEMORY_CLASSES:
            raw_items = payload.get(name)
            if not isinstance(raw_items, list):
                continue
            seen: set[str] = set()
            for raw in raw_items:
                try:
                    item = _parse(name, raw)
                except LibraryError:
                    continue
                key = _key(name, item)
                if key in seen:
                    continue
                seen.add(key)
                if isinstance(raw, dict) and raw.get("noted_at"):
                    item["noted_at"] = str(raw["noted_at"])
                queues[name].append(item)
            del queues[name][self.capacity[name]:]
        return queues

    # -- writes -----------------------------------------------------------------

    def note(
        self,
        memory_class: str,
        fields: dict[str, Any],
        *,
        session_id: str | None,
        remove: bool = False,
    ) -> dict[str, Any]:
        """Add or replace one item on top of its queue, or remove it by key."""

        if memory_class not in MEMORY_CLASSES:
            raise LibraryError(
                f"Unknown library memory class '{memory_class}'; use one of "
                + ", ".join(MEMORY_CLASSES)
                + "."
            )
        key_field, _others = FIELDS[memory_class]
        with self.store._lock:
            self.store._require_lease(session_id)
            queues = self.load()
            queue = queues[memory_class]
            if remove:
                key = _clean(fields.get(key_field), key_field).casefold()
                kept = [item for item in queue if _key(memory_class, item) != key]
                if len(kept) == len(queue):
                    raise LibraryError(
                        f"No {memory_class} item has that {key_field}; nothing was removed."
                    )
                queues[memory_class] = kept
                self._save(queues)
                return {"class": memory_class, "removed": True, "count": len(kept)}
            item = _parse(memory_class, fields)
            _refuse_secret(" ".join(item.values()), "memory note")
            key = _key(memory_class, item)
            replaced = any(_key(memory_class, old) == key for old in queue)
            queue = [old for old in queue if _key(memory_class, old) != key]
            item["noted_at"] = utc_now_iso()
            queue.insert(0, item)
            evicted = queue[self.capacity[memory_class]:]
            queues[memory_class] = queue[: self.capacity[memory_class]]
            self._save(queues)
        return {
            "class": memory_class,
            "replaced": replaced,
            "evicted": [item[key_field] for item in evicted],
            "count": len(queues[memory_class]),
        }

    def absorb(self, payload: object, *, replace: bool) -> dict[str, Any]:
        """Take in another library's memory, from an archive (§20).

        `replace` (a restore) makes the archive's queues the library's own. Otherwise
        (a merge) this library's items keep their place on top and the archive's
        new keys go below them, so a full queue drops the archive's oldest items
        first. Invalid items and items that look like credentials are skipped. The
        caller holds the store lock and the write lease.
        """

        incoming = payload if isinstance(payload, dict) else {}
        queues = {name: [] for name in MEMORY_CLASSES} if replace else self.load()
        report: dict[str, Any] = {"added": 0, "skipped": 0, "dropped": 0}
        for name in MEMORY_CLASSES:
            raw_items = incoming.get(name)
            if not isinstance(raw_items, list):
                continue
            queue = queues[name]
            seen = {_key(name, item) for item in queue}
            for raw in raw_items:
                try:
                    item = _parse(name, raw)
                    _refuse_secret(" ".join(item.values()), "memory note")
                except LibraryError:
                    report["skipped"] += 1
                    continue
                key = _key(name, item)
                if key in seen:
                    continue
                seen.add(key)
                if isinstance(raw, dict) and raw.get("noted_at"):
                    item["noted_at"] = str(raw["noted_at"])
                queue.append(item)
                report["added"] += 1
            capacity = self.capacity[name]
            report["dropped"] += max(0, len(queue) - capacity)
            del queue[capacity:]
        self._save(queues)
        return report

    def _save(self, queues: dict[str, list[dict[str, str]]]) -> None:
        payload: dict[str, Any] = {"schema": MEMORY_SCHEMA_VERSION}
        payload.update({name: queues[name] for name in MEMORY_CLASSES if queues[name]})
        _write_json(self.path, payload)


def _clean(value: object, label: str) -> str:
    text = " ".join(str(value or "").split())
    if not text:
        raise LibraryError(f"A library memory note needs '{label}'.")
    if len(text) > MAX_FIELD_CHARS:
        raise LibraryError(f"'{label}' is longer than {MAX_FIELD_CHARS} characters.")
    return text


def _parse(memory_class: str, raw: object) -> dict[str, str]:
    if not isinstance(raw, dict):
        raise LibraryError("A library memory item must be an object.")
    key_field, others = FIELDS[memory_class]
    item = {key_field: _clean(raw.get(key_field), key_field)}
    for name in others:
        item[name] = _clean(raw.get(name), name)
    return item


def _key(memory_class: str, item: dict[str, str]) -> str:
    return item[FIELDS[memory_class][0]].casefold()
