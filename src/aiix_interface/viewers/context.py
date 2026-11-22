"""`/debug.context.show`: the active session's canonical contexts, live.

Each poll rebuilds the contexts through the same `build_session_inference_context`
the dump commands use, so `context.html` shows exactly what the next inference
would carry -- prompt, tool instructions, conversation -- for every agent in the
session, not a frontend-side approximation.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any, Hashable

from aiix_interface.viewers.server import SnapshotSource

ContextBuilder = Callable[[Path, str], list[dict[str, Any]]]

CONTEXT_PAGE = "context.html"


def _default_builder(workspace: Path, session_id: str) -> list[dict[str, Any]]:
    from aiix.inference_context import build_session_inference_context

    return build_session_inference_context(workspace, session_id)


class ContextSnapshotSource(SnapshotSource):
    """Build `{session_id, contexts, error}` for the active session."""

    def __init__(
        self,
        workspace: Path,
        session_id: Callable[[], str | None],
        builder: ContextBuilder = _default_builder,
    ) -> None:
        super().__init__()
        self._workspace = workspace
        self._session_id = session_id
        self._builder = builder

    def cache_key(self) -> Hashable:
        # Read per call, so the view follows `/session` switches inside the TTL.
        return self._session_id()

    def build(self) -> dict[str, Any]:
        # A build failure is reported, not raised: the page keeps its last good
        # tree and shows the error beside it.
        session_id = self._session_id()
        contexts: list[dict[str, Any]] = []
        error: str | None = None
        if not session_id:
            error = "No active session exists."
        else:
            try:
                contexts = self._builder(self._workspace, session_id)
            except Exception as exc:  # noqa: BLE001 - report, never kill the view
                error = f"{type(exc).__name__}: {exc}"
        return {"session_id": session_id, "contexts": contexts, "error": error}
