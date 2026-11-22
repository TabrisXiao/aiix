"""`/debug.xlibrary.show`: the workspace's xlibrary library, live.

Each poll resolves the module's settings from the workspace configuration and
reads the library through the module's own read-only snapshot
(`modules.xlibrary.view`): documents and versions from the catalog, which files
have text, integrity flags, desks and their owners, library memory, the write
lease, and which optional extractors (PDF, Word, OCR) and embedding cache are
available. Nothing is started, locked, or created by reading.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

from aiix_interface.viewers.server import SnapshotSource

XLIBRARY_PAGE = "xlibrary.html"
LibraryBuilder = Callable[[Path], dict[str, Any]]


def build_xlibrary_view(workspace: Path) -> dict[str, Any]:
    """Return the library snapshot, or `{enabled: false}` when the module is off."""

    from aiix.modules.manager import MODULE_DATA_DIRNAME
    from aiix.orchestration.workspace import Workspace, load_core_config

    resolved = workspace.expanduser().resolve()
    modules = load_core_config(Workspace(resolved)).get("modules") or {}
    item = modules.get("xlibrary") if isinstance(modules, dict) else None
    item = item if isinstance(item, dict) else {}
    if not item.get("enabled"):
        return {
            "enabled": False,
            "error": None,
            "hint": "The xlibrary module is not enabled: aiix-module enable xlibrary",
        }
    from modules.xlibrary.view import build_library_view

    settings = item.get("settings") if isinstance(item.get("settings"), dict) else {}
    view = build_library_view(resolved / MODULE_DATA_DIRNAME / "xlibrary", settings)
    view["enabled"] = True
    return view


class XlibrarySnapshotSource(SnapshotSource):
    """Build the library view for one workspace."""

    def __init__(self, workspace: Path, builder: LibraryBuilder = build_xlibrary_view) -> None:
        super().__init__()
        self._workspace = workspace
        self._builder = builder

    def build(self) -> dict[str, Any]:
        return self._builder(self._workspace)
