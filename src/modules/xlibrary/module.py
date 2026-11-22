"""Official xlibrary module: an agent-managed store for the user's own documents.

The module contributes the library store, its `xlibrary_*` tools, the `xlibrary`
librarian subagent area with a private desk per librarian and a shell guard, the
library's own memory, and two context blocks: the librarian's (desk, card, and
library memory) and a short card telling main agents to delegate library work.
Design: `docs/xlibrary-design.md`.
"""

from __future__ import annotations

from pathlib import Path

from aiix.modules import ModuleHostContext

from .context import AREA, LibraryContext
from .desk import DeskManager
from .memory import LibraryMemory
from .store import LibraryStore
from .tools import TOOL_GROUP, LibraryTools

AREA_PROMPT = Path(__file__).resolve().parent / "resources" / "areas" / "xlibrary.md"
AREA_DESCRIPTION = (
    "Store, organize, find, retrieve, version, and remove the user's personal and "
    "work documents in the AIIX library, which persists across sessions."
)


class LibraryModule:
    """Declare the library's units, tools, librarian area, guard, and context."""

    def __init__(self, host: ModuleHostContext) -> None:
        self.host = host
        self.store = LibraryStore(host.data_dir, host.settings)
        self.desks = DeskManager(
            self.store, host.settings, shell_job_active=host.shell_job_active
        )
        self.memory = LibraryMemory(self.store, host.settings)
        self.context = LibraryContext(self.store, self.memory, self.desks)

    def register(self, registrar) -> None:
        LibraryTools(self.store, memory=self.memory, desks=self.desks).register(registrar)
        registrar.add_agent_area(
            AREA,
            description=AREA_DESCRIPTION,
            prompt=AREA_PROMPT.read_text(encoding="utf-8"),
            audiences=("subagent",),
            tool_groups=("local", TOOL_GROUP),
            max_iterations=16,
            summary_budget=4000,
            workspace=self.desks.create,
            on_end=self.desks.release,
        )
        registrar.add_shell_guard(AREA, self.desks.guard)
        registrar.add_context_provider(self.context.contribute, priority=60)
        registrar.add_unit(self.store)
        registrar.add_unit(self.desks)


def create_module(host: ModuleHostContext) -> LibraryModule:
    """Create the official xlibrary module for one AIIX workspace."""

    return LibraryModule(host)
