"""Loopback HTTP server shared by the live developer viewers.

Each `/debug.<subject>.show` command starts one `LoopbackViewer` per frontend.
The page it serves polls `/api/snapshot`; the server answers from a
`SnapshotSource`, which builds the subject's payload, caches it briefly, and
fingerprints it so an unchanged poll costs one `{"unchanged": true}` reply.

A viewer is a developer aid, not a backend participant: its source reads
persisted state and never sends a `PortPackage`. The server binds 127.0.0.1
only, rejects any other `Host` header (DNS rebinding), and every request must
carry the random token minted at start, so another local page cannot read it.
"""

from __future__ import annotations

import hashlib
import json
import secrets
import threading
import time
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
from typing import Any, Hashable
from urllib.parse import parse_qs, urlsplit

# Polls inside this window reuse the last build; the pages poll more slowly than
# this, so the cache only absorbs a second tab or a quick manual refresh.
_SNAPSHOT_TTL_SECONDS = 0.75


class SnapshotSource:
    """Build, cache, and fingerprint one viewer's payload.

    Subclasses implement `cache_key()` -- a change in it bypasses the cache, as a
    session switch must -- and `build()`, which returns the payload body. A build
    is expected to report its own failures in an `error` field; anything it lets
    escape is caught here, so the page keeps polling.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._cached: tuple[Hashable, float, dict[str, Any]] | None = None

    def cache_key(self) -> Hashable:
        return None

    def build(self) -> dict[str, Any]:
        raise NotImplementedError

    def snapshot(self, *, force: bool = False) -> dict[str, Any]:
        """Return the payload body plus `revision` and `generated_at`."""

        key = self.cache_key()
        with self._lock:
            now = time.monotonic()
            if (
                not force
                and self._cached is not None
                and self._cached[0] == key
                and now - self._cached[1] < _SNAPSHOT_TTL_SECONDS
            ):
                return self._cached[2]
            try:
                body = self.build()
            except Exception as exc:  # noqa: BLE001 - report, never kill the view
                body = {"error": f"{type(exc).__name__}: {exc}"}
            encoded = json.dumps(body, sort_keys=True, ensure_ascii=False, default=str)
            payload = {
                **body,
                "revision": hashlib.sha1(encoded.encode("utf-8")).hexdigest()[:16],
                "generated_at": datetime.now(timezone.utc).isoformat(),
            }
            self._cached = (key, now, payload)
            return payload


def _page_html(page: str) -> bytes:
    return resources.files("aiix_interface.viewers").joinpath(page).read_bytes()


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
        if parts.path == "/api/snapshot":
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

    def __init__(self, source: SnapshotSource, token: str, page: bytes) -> None:
        super().__init__(("127.0.0.1", 0), _Handler)
        self.source = source
        self.token = token
        self.page = page


class LoopbackViewer:
    """Own one frontend's loopback server for one viewer page."""

    def __init__(self, source: SnapshotSource, page: str) -> None:
        self._source = source
        self._page = page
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
            server = _ViewerHTTPServer(
                self._source, secrets.token_urlsafe(18), _page_html(self._page)
            )
            thread = threading.Thread(
                target=server.serve_forever,
                kwargs={"poll_interval": 0.25},
                name=f"aiix-viewer-{self._page}",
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
