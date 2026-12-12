"""Read-only viewer for the selected memory module."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

from aiix_interface.viewers.server import SnapshotSource

MemoryBuilder = Callable[[Path, Path | None], dict[str, Any]]

MEMORY_PAGE = "memory.html"


def _select(workspace: Path) -> MemoryBuilder:
    """Resolve the viewer once when opening a live snapshot source."""

    from aiix.modules.manager import ModuleManager
    from aiix.orchestration.workspace import Workspace, load_core_config

    manager = ModuleManager(workspace_root=workspace, runtime_registry=None,
                            config=load_core_config(Workspace(workspace)).get("modules"))
    manager.load_enabled(inspect_only=True)
    if not manager.memory or not manager.memory.viewer:
        return lambda *_: {"classes": [], "error": "No active memory viewer."}
    return manager.memory.viewer


def build_memory_view(workspace: Path, memory_path: Path | None) -> dict[str, Any]:
    return _select(workspace)(workspace, memory_path)


class MemorySnapshotSource(SnapshotSource):
    """Build the memory view for one workspace's memory file."""

    def __init__(
        self,
        workspace: Path,
        memory_path: Path | None = None,
        builder: MemoryBuilder | None = None,
    ) -> None:
        super().__init__()
        self._workspace = workspace
        self._memory_path = memory_path
        self._builder = builder or _select(workspace)

    def build(self) -> dict[str, Any]:
        return self._builder(self._workspace, self._memory_path)
