"""Developer aids: live, foldable browser views of backend state.

`/debug.context.show` shows each agent's canonical context,
`/debug.memory.show` the shared memory file, and `/debug.xlibrary.show` the
xlibrary module's library. All run on `LoopbackViewer`.
"""

from aiix_interface.viewers.context import CONTEXT_PAGE, ContextSnapshotSource
from aiix_interface.viewers.memory import (
    MEMORY_PAGE,
    MemorySnapshotSource,
    build_memory_view,
)
from aiix_interface.viewers.server import LoopbackViewer, SnapshotSource
from aiix_interface.viewers.xlibrary import (
    XLIBRARY_PAGE,
    XlibrarySnapshotSource,
    build_xlibrary_view,
)

__all__ = [
    "CONTEXT_PAGE",
    "MEMORY_PAGE",
    "ContextSnapshotSource",
    "LoopbackViewer",
    "MemorySnapshotSource",
    "SnapshotSource",
    "XLIBRARY_PAGE",
    "XlibrarySnapshotSource",
    "build_memory_view",
    "build_xlibrary_view",
]
