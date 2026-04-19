"""Memory placeholder signatures for the aiix prototype."""

from __future__ import annotations

from aiix.domain.models import MemoryRecord


def load_memory_for_session(session_id: str) -> list[MemoryRecord]:
    """Return session memory placeholders.

    Memory is intentionally skipped for the first prototype phase. This
    function exists only to reserve the integration point for later work.
    """

    return []


def save_memory_record(memory: MemoryRecord) -> None:
    """Accept a memory record without persisting it yet.

    This placeholder makes the future memory write path explicit while keeping
    the current prototype focused on transport, sessions, and runtime flow.
    """

    _ = memory
