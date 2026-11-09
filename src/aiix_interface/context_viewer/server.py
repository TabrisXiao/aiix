"""Live browser view of the active session's canonical contexts.

`/debug.context.show` starts one loopback HTTP server per frontend. The page it
serves polls `/api/context` and redraws a foldable tree -- prompt, tool
instructions, conversation -- for every agent in the session. Each poll rebuilds
the contexts through the same `build_session_inference_context` the dump commands
use, so the view shows exactly what the next inference would carry, not a
frontend-side approximation.

The server is a developer aid, not a backend participant: it reads persisted
session state through the existing read-only builder and never sends a
`PortPackage`. It binds 127.0.0.1 only, and every request must carry the random
token minted at start, so another local page cannot read the transcript.
"""

from __future__ import annotations

import hashlib
import json
import secrets
import threading
import time
from collections.abc import Callable
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

ContextBuilder = Callable[[Path, str], list[dict[str, Any]]]

# Polls inside this window reuse the last build; the page polls more slowly than
# this, so the cache only absorbs a second tab or a quick manual refresh.
_SNAPSHOT_TTL_SECONDS = 0.75


def _default_builder(workspace: Path, session_id: str) -> list[dict[str, Any]]:
    from aiix.inference_context import build_session_inference_context

    return build_session_inference_context(workspace, session_id)


class ContextSnapshotSource:
    """Build, cache, and fingerprint the active session's canonical contexts."""

    def __init__(
        self,
        workspace: Path,
        session_id: Callable[[], str | None],
        builder: ContextBuilder = _default_builder,
    ) -> None:
        self._workspace = workspace
        self._session_id = session_id
        self._builder = builder
        self._lock = threading.Lock()
        self._cached: tuple[str | None, float, dict[str, Any]] | None = None

    def snapshot(self, *, force: bool = False) -> dict[str, Any]:
        """Return `{session_id, revision, generated_at, contexts, error}`.

        The session id is read per call, so the view follows `/session` switches.
        A build failure is reported in the payload rather than raised: the page
        keeps its last good tree and shows the error beside it.
        """

        session_id = self._session_id()
        with self._lock:
            now = time.monotonic()
            if (
                not force
                and self._cached is not None
                and self._cached[0] == session_id
                and now - self._cached[1] < _SNAPSHOT_TTL_SECONDS
            ):
                return self._cached[2]
            contexts: list[dict[str, Any]] = []
            error: str | None = None
            if not session_id:
                error = "No active session exists."
            else:
                try:
                    contexts = self._builder(self._workspace, session_id)
                except Exception as exc:  # noqa: BLE001 - report, never kill the view
                    error = f"{type(exc).__name__}: {exc}"
            body = json.dumps(
                {"session_id": session_id, "contexts": contexts, "error": error},
                sort_keys=True,
                ensure_ascii=False,
                default=str,
            )
            payload = {
                "session_id": session_id,
                "revision": hashlib.sha1(body.encode("utf-8")).hexdigest()[:16],
                "generated_at": datetime.now(timezone.utc).isoformat(),
                "contexts": contexts,
                "error": error,
            }
            self._cached = (session_id, now, payload)
            return payload


def _page_html() -> bytes:
    return (
        resources.files("aiix_interface.context_viewer")
        .joinpath("page.html")
        .read_bytes()
    )


class _Handler(BaseHTTPRequestHandler):
    server: "_ViewerHTTPServer"

    def do_GET(self) -> None:  # noqa: N802 - http.server naming
        parts = urlsplit(self.path)
        query = parse_qs(parts.query)
        if not self._authorized(query):
            self._send(HTTPStatus.FORBIDDEN, b"forbidden", "text/plain; charset=utf-8")
            return
        if parts.path in {"/", "/index.html"}:
            self._send(HTTPStatus.OK, self.server.page, "text/html; charset=utf-8")
            return
        if parts.path == "/api/context":
            snapshot = self.server.source.snapshot(force="force" in query)
            since = (query.get("since") or [""])[0]
            if since and since == snapshot["revision"]:
                body: dict[str, Any] = {
                    "unchanged": True,
                    "revision": snapshot["revision"],
                    "generated_at": snapshot["generated_at"],
                }
            else:
                body = snapshot
            self._send(
                HTTPStatus.OK,
                json.dumps(body, ensure_ascii=False, default=str).encode("utf-8"),
                "application/json; charset=utf-8",
            )
            return
        self._send(HTTPStatus.NOT_FOUND, b"not found", "text/plain; charset=utf-8")

    def _authorized(self, query: dict[str, list[str]]) -> bool:
        # The Host check closes DNS rebinding; the token closes other local pages.
        host = (self.headers.get("Host") or "").lower()
        port = self.server.server_address[1]
        if host not in {f"127.0.0.1:{port}", f"localhost:{port}"}:
            return False
        token = (query.get("t") or [""])[0]
        return secrets.compare_digest(token, self.server.token)

    def _send(self, status: HTTPStatus, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        # The TUI owns the terminal; request logging would scribble over it.
        return


class _ViewerHTTPServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, source: ContextSnapshotSource, token: str) -> None:
        super().__init__(("127.0.0.1", 0), _Handler)
        self.source = source
        self.token = token
        self.page = _page_html()


class ContextViewer:
    """Own one frontend's loopback context-viewer server."""

    def __init__(self, source: ContextSnapshotSource) -> None:
        self._source = source
        self._lock = threading.Lock()
        self._server: _ViewerHTTPServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def running(self) -> bool:
        return self._server is not None

    @property
    def url(self) -> str | None:
        server = self._server
        if server is None:
            return None
        return f"http://127.0.0.1:{server.server_address[1]}/?t={server.token}"

    def start(self) -> tuple[str, bool]:
        """Start the server if needed; return `(url, newly_started)`."""

        with self._lock:
            if self._server is not None:
                return self.url or "", False
            server = _ViewerHTTPServer(self._source, secrets.token_urlsafe(18))
            thread = threading.Thread(
                target=server.serve_forever,
                kwargs={"poll_interval": 0.25},
                name="aiix-context-viewer",
                daemon=True,
            )
            thread.start()
            self._server = server
            self._thread = thread
            return self.url or "", True

    def stop(self) -> bool:
        """Stop the server; return whether one was running."""

        with self._lock:
            server, thread = self._server, self._thread
            self._server = None
            self._thread = None
        if server is None:
            return False
        server.shutdown()
        server.server_close()
        if thread is not None:
            thread.join(timeout=5)
        return True
