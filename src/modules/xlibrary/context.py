"""Context the library contributes: the librarian's block and the main-agent card.

The librarian (`origin.agent_area == "xlibrary"`) gets its desk and export
locations, the library card, and the library memory. That block is built once, at
the librarian's first inference, and reused for the rest of its run so its prompt
stays stable; library memory it writes meanwhile is in the file, not the block.

A main agent (`origin.parent_runtime_id is None`) gets a short card: document
counts by top-level folder and the rule to delegate every library task. It never
names a document, so no confidential title reaches the main agent's context.
Every other agent gets nothing.
"""

from __future__ import annotations

import threading
from typing import Any

from aiix.domain.context_graph import PromptPart

from .desk import DeskManager
from .memory import CONVENTIONS, LESSONS, PREFERENCES, LibraryMemory
from .store import LibraryStore

AREA = "xlibrary"
SOURCE = "module:xlibrary"
RECENT_DOCUMENTS = 10
PROMPT_LESSONS = 15


class LibraryContext:
    """Build the library's prompt parts for one inference."""

    def __init__(self, store: LibraryStore, memory: LibraryMemory, desks: DeskManager) -> None:
        self.store = store
        self.memory = memory
        self.desks = desks
        self._lock = threading.Lock()
        self._librarian_blocks: dict[str, str] = {}
        desks.on_release(self.forget)

    def forget(self, runtime_id: str) -> None:
        with self._lock:
            self._librarian_blocks.pop(runtime_id, None)

    def contribute(self, request: Any) -> tuple[PromptPart, ...]:
        origin = request.origin
        if origin.agent_area == AREA:
            return (
                PromptPart(
                    kind="module_xlibrary_librarian",
                    source=SOURCE,
                    content=self._librarian_block(origin),
                ),
            )
        if origin.parent_runtime_id is None:
            return (
                PromptPart(
                    kind="module_xlibrary_card",
                    source=SOURCE,
                    content=self.main_card(),
                ),
            )
        return ()

    # -- main agent -------------------------------------------------------------

    def main_card(self) -> str:
        stats = self.store.stats()
        count = stats["documents"]
        if count:
            areas = ", ".join(f"{name} {number}" for name, number in stats["top_level"].items())
            head = f"AIIX library: {count} document{'s' if count != 1 else ''} ({areas})."
        else:
            head = "AIIX library: no documents yet."
        return "\n".join(
            [
                head,
                "The library keeps the user's documents across sessions. To file, find, "
                "retrieve, reorganize, or remove a user document, delegate to the "
                f"`{AREA}` subagent area with a self-contained task. Include file paths, "
                "the intent, any filing instruction the user gave, and what the user "
                "said a file is and how sensitive it is. If the librarian reports that it "
                "needs to know what a file is, ask the user, then delegate again with the "
                "answer. Ask it to export "
                "a file when you need to read or attach it. You have no library tools "
                "yourself, so every library lookup is a delegation.",
            ]
        )

    # -- librarian --------------------------------------------------------------

    def _librarian_block(self, origin: Any) -> str:
        with self._lock:
            cached = self._librarian_blocks.get(origin.runtime_id)
        if cached is not None:
            return cached
        block = self.librarian_block(origin)
        with self._lock:
            self._librarian_blocks.setdefault(origin.runtime_id, block)
            return self._librarian_blocks[origin.runtime_id]

    def librarian_block(self, origin: Any) -> str:
        owner = self.desks.owner(origin.runtime_id) or {}
        session_workspace = str(owner.get("session_workspace") or "")
        stats = self.store.stats()
        lines = ["LIBRARIAN WORKSPACE", f"Your desk (shell working directory): {origin.workspace}"]
        if session_workspace:
            lines.append(
                "Session workspace (where xlibrary_export delivers, under "
                f"{self.store.export_dir}/ by default): {session_workspace}"
            )
        holder = self.store.lease_holder()
        if holder is not None and holder[0] != _pid():
            lines.append(
                "The library is open for writing in another AIIX process: it is "
                "read-only for you. Report that instead of retrying writes."
            )
        lines.extend(["", "LIBRARY CARD"])
        lines.append(
            f"Documents: {stats['documents']} live, {stats['trashed']} in trash."
        )
        if stats["top_level"]:
            lines.append("Top-level folders:")
            lines.extend(f"- /{name}: {number}" for name, number in stats["top_level"].items())
        recent = self.store.recent(RECENT_DOCUMENTS)
        if recent:
            lines.append("Recently changed or read:")
            lines.extend(
                f"- {item['doc_id']} {item['path']} \"{item['title']}\""
                + (f" ({item['status']})" if item["status"] != "active" else "")
                for item in recent
            )
        queues = self.memory.load()
        lines.extend(
            [
                "",
                "LIBRARY MEMORY (as of your start; may be outdated, check the catalog "
                "when it matters)",
            ]
        )
        lines.append("Conventions (how this library is organized):")
        lines.extend(_items(queues[CONVENTIONS], lambda item: item["rule"]))
        lines.append("Preferences (the user's filing instructions):")
        lines.extend(_items(queues[PREFERENCES], lambda item: item["text"]))
        lines.append("Lessons (from earlier library work):")
        lines.extend(
            _items(
                queues[LESSONS][:PROMPT_LESSONS],
                lambda item: f"{item['situation']}: {item['lesson']}",
            )
        )
        return "\n".join(lines)


def _items(items: list[dict[str, str]], render) -> list[str]:
    if not items:
        return ["- (none yet)"]
    return [f"- {render(item)}" for item in items]


def _pid() -> int:
    import os

    return os.getpid()
