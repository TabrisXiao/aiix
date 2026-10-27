"""Session-independent memory service for aiix."""

from __future__ import annotations

import os
import re
import threading

from aiix.config.memory_settings import MemorySettings
from aiix.domain.memory import (
    BEHAVIOR,
    CONVERSATION,
    KEY_INFO,
    BehaviorMemory,
    KeyInfoMemory,
    MemoryItem,
)
from aiix.storage.base import StorageProvider
from aiix.unit import AiixUnit

HISTORICAL_NOTE = (
    "These come from earlier conversations and may have changed since; confirm "
    "with the user when it matters."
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


class SimpleMemoryService(AiixUnit):
    """Own the memory file every session shares, and its exclusive write lease.

    Memory is five most-recent-first queues (see `aiix.domain.memory`). One
    session at a time holds the write lease: the session the orchestrator created
    or resumed last in this process, unless another live process already holds
    it. Every other session reads only, and its recalls do not reorder queues.

    Each class can be switched off in `core.memory`; a disabled class neither
    registers nor recalls. Recall placement per class:

    - behavior: rendered into the prompt's behavior section, fixed per session;
    - conversation: abstracts rendered into the prompt, fixed per session;
    - experience, key information, terms: recalled only by search.
    """

    def __init__(
        self,
        storage: StorageProvider,
        settings: MemorySettings | None = None,
    ) -> None:
        """Store the storage provider and per-class settings."""

        super().__init__()
        self._storage = storage
        self._settings = settings or MemorySettings()
        # One lock for every read-modify-write of the shared file.
        self._lock = threading.Lock()
        self._snapshots: dict[str, dict[str, str]] = {}
        self.start()

    @property
    def location(self) -> str:
        """Return where the loaded memory file lives."""

        return self._storage.memories.location

    @property
    def settings(self) -> MemorySettings:
        """Return the per-class settings."""

        return self._settings

    # -- Lease ------------------------------------------------------------------

    def claim(self, session_id: str) -> bool:
        """Give `session_id` the write lease when it is free; return writability."""

        with self._lock:
            return self._storage.memories.acquire_lease(session_id) is None

    def can_write(self, session_id: str) -> bool:
        """Return whether `session_id` currently holds the write lease."""

        holder = self._storage.memories.lease_holder()
        return holder == (os.getpid(), session_id)

    def lease_session(self) -> str | None:
        """Return the session in this process that holds the lease, if any."""

        holder = self._storage.memories.lease_holder()
        if holder is None or holder[0] != os.getpid():
            return None
        return holder[1]

    def release(self, session_id: str | None = None) -> None:
        """Release this process's lease, or only `session_id`'s."""

        with self._lock:
            self._storage.memories.release_lease(session_id)

    # -- Read, register, recall -------------------------------------------------

    def list_items(self, memory_class: str) -> list[MemoryItem]:
        """Return one class's queue, most recent first."""

        return self._storage.memories.load().items(memory_class)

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
            queues = self._storage.memories.load()
            removed = (
                replaces is not None
                and replaces != item.key()
                and queues.remove(memory_class, replaces)
            )
            changed = queues.register(item, self._settings.capacity(memory_class))
            if changed or removed:
                self._storage.memories.save(queues)
        return True

    def register_as_process(self, item: MemoryItem) -> bool:
        """Register bookkeeping that belongs to no live agent turn.

        Used for the conversation record of a session that just ended, which may
        already have handed the lease to the next session of this process. It
        needs this *process* to hold the lease, so another process's memory file
        stays untouched.
        """

        session_id = self.lease_session()
        return session_id is not None and self.register(session_id, item)

    def touch(self, session_id: str, memory_class: str, key: str) -> None:
        """Move a recalled item to the top, when this session may write."""

        if not self._settings.enabled(memory_class) or not self.can_write(session_id):
            return
        with self._lock:
            queues = self._storage.memories.load()
            if queues.touch(memory_class, key):
                self._storage.memories.save(queues)

    def promote_candidate_memory(
        self,
        session_id: str,
        content: str,
        kind: str = "fact",
    ) -> MemoryItem | None:
        """Register one *validated* topic-fold candidate in its matching class.

        The summarizer marks candidates and never decides, so nothing reaches
        memory until a promotion step like this one accepts it. Returns `None` when
        nothing was stored, so the candidate stays a candidate.
        """

        text = re.sub(r"\s+", " ", content.strip())
        if not text:
            return None
        memory_class = candidate_class(kind)
        item: MemoryItem = (
            BehaviorMemory(text=text)
            if memory_class == BEHAVIOR
            else KeyInfoMemory(text=text)
        )
        return item if self.register(session_id, item) else None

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
            queues = self._storage.memories.load()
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

        self._storage.memories.release_lease()
