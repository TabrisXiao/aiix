"""Session-independent memory service for aiix."""

from __future__ import annotations

import os
import threading
from dataclasses import dataclass
from datetime import date

from modules.memory.settings import MemorySettings
from modules.memory.records import (
    BEHAVIOR,
    SystemMemory,
    CONVERSATION,
    KEY_INFO,
    MemoryItem,
)
from modules.memory.repository import MemoryRepository, environment_scope
from aiix.unit import AiixUnit

HISTORICAL_NOTE = (
    "Historical observations only. Always follow current user instructions, "
    "tool policy and current evidence over these records. If unsure, ask the user."
)

# Topic-fold candidates carry the summarizer's coarse kind. Preferences about the
# agent's conduct are behavior; anything else is key information.
_CANDIDATE_CLASSES = {
    "behavior": BEHAVIOR,
    "preference": BEHAVIOR,
    "fact": KEY_INFO,
}


def candidate_class(kind: str) -> str:
    """Return the memory class a topic-fold candidate of `kind` belongs to."""

    return _CANDIDATE_CLASSES.get(kind, KEY_INFO)


@dataclass(slots=True, frozen=True)
class FilingEdit:
    """One change to the memory file, decided before the write lock is taken.

    `item` is stored at the top of its class (`None` for a pure drop); `removes`
    are the stored items it replaces or drops. With `refresh`, `item` is an item
    already stored, re-added as it is so its `added` day becomes today.
    """

    item: MemoryItem | None
    removes: tuple[MemoryItem, ...] = ()
    refresh: bool = False


class MemoryStore(AiixUnit):
    """Own the memory file every session shares, and its exclusive write lease.

    Memory is most-recent-first queues (see `modules.memory.records`). One
    session at a time holds the write lease: the session the orchestrator created
    or resumed last in this process, unless another live process already holds
    it. Every other session reads only, and its recalls do not reorder queues.

    Each class can be switched off in `core.modules.memory.settings`; a disabled class neither
    registers nor recalls. Recall placement per class:

    - behavior: rendered into the prompt's behavior section, fixed per session;
    - conversation: abstracts rendered into the prompt, fixed per session;
    - system, experience, key information and terms: eligible for local retrieval.
    """

    def __init__(
        self,
        repository: MemoryRepository,
        settings: MemorySettings | None = None,
    ) -> None:
        """Store the storage provider and per-class settings."""

        super().__init__()
        self._repository = repository
        self.scope = environment_scope(create=True)
        self._claimed = None
        self._settings = settings or MemorySettings()
        # One lock for every read-modify-write of the shared file.
        self._lock = threading.RLock()
        self._snapshots: dict[str, dict[str, str]] = {}
        self.start()

    @property
    def location(self) -> str:
        """Return where the loaded memory file lives."""

        return self._repository.location

    @property
    def settings(self) -> MemorySettings:
        """Return the per-class settings."""

        return self._settings

    # -- Lease ------------------------------------------------------------------

    def claim(self, session_id: str) -> bool:
        """Give `session_id` the write lease when it is free; return writability."""

        with self._lock:
            if self._repository.acquire_lease(session_id) is not None:
                return False
            self._claimed = session_id
            return True

    def can_write(self, session_id: str) -> bool:
        """Return whether `session_id` currently holds the write lease."""

        holder = self._repository.lease_holder()
        return holder == (os.getpid(), session_id)

    def lease_session(self) -> str | None:
        """Return the session in this process that holds the lease, if any."""

        holder = self._repository.lease_holder()
        if holder is None or holder[0] != os.getpid():
            return None
        return holder[1]

    def release(self, session_id: str | None = None) -> None:
        """Release this process's lease, or only `session_id`'s."""

        with self._lock:
            self._repository.release_lease(session_id)

    # -- Read, register, recall -------------------------------------------------

    def list_items(self, memory_class: str) -> list[MemoryItem]:
        """Return one class's queue, most recent first."""

        return self.eligible(self.snapshot(), memory_class)

    def snapshot(self):
        with self._lock:
            return self._repository.load()

    def eligible(self, queues, memory_class):
        if not self.settings.enabled(memory_class):
            return []
        return [item for item in queues.items(memory_class)
                if not isinstance(item, SystemMemory) or (self.scope and item.scope == self.scope)]

    def apply(self, session_id, edits, today=None):
        """Apply filing edits in one atomic save; return the edits that applied.

        Each edit is checked on its own against the current file: every item it
        replaces, drops or refreshes must still be stored exactly as the filer saw
        it, and a new item may not take the key of another stored item. An edit
        that fails a check is skipped; the others still apply.
        """

        today = today or date.today()
        with self._lock:
            if not self.can_write(session_id):
                return []
            current = self._repository.load()
            applied = []
            for edit in edits:
                touched = [*edit.removes, *([edit.item] if edit.refresh else [])]
                classes = {old.memory_class for old in touched}
                if edit.item is not None:
                    classes.add(edit.item.memory_class)
                if not all(self.settings.enabled(cls) for cls in classes):
                    continue
                if any(isinstance(i, SystemMemory) and (not self.scope or i.scope != self.scope)
                       for i in [*touched, *([edit.item] if edit.item else [])]):
                    continue
                if any(old not in current.items(old.memory_class) for old in touched):
                    continue
                if edit.item is not None and not edit.refresh:
                    removed = {(old.memory_class, old.key()) for old in edit.removes}
                    if any(i.key() == edit.item.key()
                           and (i.memory_class, i.key()) not in removed
                           for i in current.items(edit.item.memory_class)):
                        continue
                recalled = None
                for old in edit.removes:
                    stamp = current.dates.get((old.memory_class, old.key()), {}).get("recalled")
                    recalled = max(filter(None, (recalled, stamp)), default=None)
                    current.remove(old.memory_class, old.key())
                if edit.item is not None:
                    current.register(edit.item, self.settings.capacity(edit.item.memory_class),
                                     today=today, recalled=recalled)
                applied.append(edit)
            if applied:
                self._repository.save(current)
            return applied

    def stamp_undated(self, session_id: str, today=None) -> bool:
        """Give items written before dates existed today's `added` day (lease holder only)."""

        with self._lock:
            if not self.can_write(session_id):
                return False
            current = self._repository.load()
            if not current.stamp(today or date.today()):
                return False
            self._repository.save(current)
            return True

    def index_batch(self, session_id, updates):
        with self._lock:
            if not self.can_write(session_id):
                return
            current = self._repository.load()
            for item, index in updates:
                if item in self.eligible(current, item.memory_class):
                    current.indexes.setdefault((item.memory_class, item.key()), index)
            if updates:
                self._repository.save(current)

    def register(
        self,
        session_id: str,
        item: MemoryItem,
        replaces: str | None = None,
    ) -> bool:
        """Register one item for `session_id`; return whether it was stored.

        `replaces` is the key of an older item this one supersedes (for example a
        changed decision), removed in the same write. Refused when the class is
        disabled or the session does not hold the lease.
        """

        memory_class = item.memory_class
        if not self._settings.enabled(memory_class) or not self.can_write(session_id):
            return False
        with self._lock:
            if not self.can_write(session_id):
                return False
            queues = self._repository.load()
            removed = (
                replaces is not None
                and replaces != item.key()
                and queues.remove(memory_class, replaces)
            )
            changed = queues.register(item, self._settings.capacity(memory_class), today=date.today())
            if changed or removed:
                self._repository.save(queues)
        return True

    def register_as_process(self, item: MemoryItem) -> bool:
        """Register bookkeeping that belongs to no live agent turn.

        Used for the conversation record of a session that just ended, which may
        already have handed the lease to the next session of this process. It
        needs this *process* to hold the lease, so another process's memory file
        stays untouched.
        """

        with self._lock:
            session_id = self.lease_session()
            return session_id is not None and self.register(session_id, item)

    def touch(self, session_id: str, memory_class: str, key: str) -> None:
        """Mark a recalled item: move it to the top and set its `recalled` day.

        Only the session holding the write lease changes anything.
        """

        if not self._settings.enabled(memory_class) or not self.can_write(session_id):
            return
        with self._lock:
            if not self.can_write(session_id):
                return
            queues = self._repository.load()
            if queues.touch(memory_class, key, today=date.today()):
                self._repository.save(queues)

    # -- Prompt blocks ----------------------------------------------------------

    def behavior_block(self, session_id: str) -> str:
        """Return remembered behavior preferences for the behavior section."""

        return self._snapshot(session_id).get(BEHAVIOR, "")

    def conversation_block(self, session_id: str) -> str:
        """Return abstracts of recent earlier conversations."""

        return self._snapshot(session_id).get(CONVERSATION, "")

    def _snapshot(self, session_id: str) -> dict[str, str]:
        """Render the prompt-resident classes once per session.

        The blocks are fixed at the session's first inference so the system prompt
        stays stable for prompt caching; memory registered later reaches the next
        session.
        """

        with self._lock:
            cached = self._snapshots.get(session_id)
            if cached is not None:
                return cached
            queues = self._repository.load()
            snapshot: dict[str, str] = {}
            if self._settings.enabled(BEHAVIOR):
                rules = [item.text for item in queues.items(BEHAVIOR)]
                if rules:
                    snapshot[BEHAVIOR] = "\n".join(
                        [
                            "Remembered user preferences about how you work. "
                            + HISTORICAL_NOTE,
                            *(f"- {rule}" for rule in rules),
                        ]
                    )
            if self._settings.enabled(CONVERSATION):
                # The session's own topics are already in its context.
                earlier = [
                    item
                    for item in queues.items(CONVERSATION)
                    if not item.ref.startswith(f"{session_id}#")
                    and not item.ref.startswith(f"{session_id}@")
                ]
                if earlier:
                    snapshot[CONVERSATION] = "\n".join(
                        [
                            "Recent conversations with this user. " + HISTORICAL_NOTE,
                            *(
                                f"- {item.title + ': ' if item.title else ''}"
                                f"{item.abstract} (ref: {item.ref})"
                                for item in earlier
                            ),
                        ]
                    )
            self._snapshots[session_id] = snapshot
            return snapshot

    def _on_stop(self) -> None:
        """Release this process's write lease."""

        if self._claimed:
            self.release(self._claimed)
