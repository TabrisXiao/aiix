"""Simple memory service for the aiix prototype."""

from __future__ import annotations

import re
from uuid import uuid4

from aiix.domain.models import MemoryRecord
from aiix.domain.protocol import utc_now_iso
from aiix.storage.base import StorageProvider
from aiix.unit import AiixUnit


class SimpleMemoryService(AiixUnit):
    """Provide the first memory implementation for the runtime.

    This service intentionally keeps the algorithm simple:
    - only session memory is implemented for real
    - user-profile memory and long-term memory are scaffolds
    - session memory stores a small number of durable-looking user notes
    - retrieval returns a bounded recent list that ACE can inject
    """

    def __init__(self, storage: StorageProvider) -> None:
        """Store the backend storage provider used for memory persistence."""

        super().__init__()
        self._storage = storage
        self.start()

    def list_session_memory(self, session_id: str, limit: int = 5) -> list[MemoryRecord]:
        """Return the most recent session memory records for one session."""

        return self._storage.memories.list_by_session(session_id)[:max(limit, 0)]

    def list_user_profile_memory(self, limit: int = 5) -> list[MemoryRecord]:
        """Return user-profile memory scaffold records.

        This remains a scaffold for now so the ACE layer has an explicit future
        integration point without needing the full implementation yet.
        """

        _ = limit
        return []

    def list_long_term_memory(self, limit: int = 5) -> list[MemoryRecord]:
        """Return long-term memory scaffold records."""

        _ = limit
        return []

    def capture_session_memory_from_user_message(
        self,
        session_id: str,
        content: str,
    ) -> MemoryRecord | None:
        """Persist one simple session memory note when the user message looks durable.

        The first implementation favors predictability over sophistication. It
        stores a session memory note only when the user message is long enough
        and looks like a request, goal, preference, or session decision.
        """

        normalized_content = self._normalize_memory_text(content)
        if not self._should_store_session_memory(normalized_content):
            return None

        existing_records = self._storage.memories.list_by_session(session_id)
        if self._is_duplicate_session_memory(normalized_content, existing_records):
            return None

        memory = MemoryRecord(
            memory_id=f"mem_{uuid4().hex[:12]}",
            scope="session",
            session_id=session_id,
            content=normalized_content,
            updated_at=utc_now_iso(),
        )
        self._storage.memories.save(memory)
        return memory

    def promote_candidate_memory(
        self,
        session_id: str,
        content: str,
        scope: str = "session",
    ) -> MemoryRecord | None:
        """Persist one *validated* candidate memory extracted when a topic folded.

        This is the deliberate channel, distinct from
        `capture_session_memory_from_user_message`: the summarizer marks candidates
        and never decides, so nothing reaches storage until a promotion step like
        this one accepts it. The durability heuristics that guard the automatic
        path are deliberately not applied — the content was already judged durable
        by whoever promoted it — but de-duplication still is.
        """

        normalized_content = self._normalize_memory_text(content)
        if not normalized_content:
            return None
        existing_records = self._storage.memories.list_by_session(session_id)
        if self._is_duplicate_session_memory(normalized_content, existing_records):
            return None
        memory = MemoryRecord(
            memory_id=f"mem_{uuid4().hex[:12]}",
            scope=scope,
            session_id=session_id,
            content=normalized_content,
            updated_at=utc_now_iso(),
        )
        self._storage.memories.save(memory)
        return memory

    def build_session_memory_block(self, session_id: str, limit: int = 5) -> str:
        """Format recent session memory into one compact ACE context block."""

        records = self.list_session_memory(session_id=session_id, limit=limit)
        if not records:
            return ""

        lines = ["Session memory:"]
        for record in records:
            lines.append(f"- {record.content}")
        return "\n".join(lines)

    def _normalize_memory_text(self, content: str) -> str:
        """Normalize one candidate memory note before scoring or saving."""

        return re.sub(r"\s+", " ", content.strip())

    def _should_store_session_memory(self, content: str) -> bool:
        """Return whether a user message is durable enough for session memory.

        This intentionally simple algorithm stores only non-trivial user text
        that looks like a goal, preference, instruction, or session decision.
        """

        if len(content) < 16:
            return False

        lowered = content.lower()
        durable_markers = (
            "goal",
            "remember",
            "prefer",
            "please",
            "use ",
            "we need",
            "we should",
            "we will",
            "i want",
            "let's",
            "this session",
            "important",
        )
        return any(marker in lowered for marker in durable_markers)

    def _is_duplicate_session_memory(
        self,
        content: str,
        existing_records: list[MemoryRecord],
    ) -> bool:
        """Return whether the candidate memory already exists in this session."""

        normalized_candidate = content.casefold()
        for record in existing_records:
            if record.content.casefold() == normalized_candidate:
                return True
        return False
