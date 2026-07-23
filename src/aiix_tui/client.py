"""Backend protocol client for the aiix TUI.

This module is the frontend's transport layer: it launches the backend subprocess
and speaks the framed stdio protocol. It is a *pure protocol client* — the only
backend imports allowed are the shared wire-format helpers (framing + envelope).
Never import aiix.runtime / aiix.application / aiix.storage here.

Requests are serialized by a lock so overlapping thread workers cannot interleave
on the same pipes. ``run_message`` streams each frame to callbacks as it arrives so
the UI can show live progress; the other request helpers are simple
request/response round-trips.
"""

from __future__ import annotations

import os
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any, Callable

from aiix.boundary.stdio_transport import (
    JSON_CONTENT_TYPE,
    TEXT_CONTENT_TYPE,
    parse_json_frame,
    parse_text_frame,
    read_frame,
    write_json_frame,
)
from aiix.domain.protocol import new_message_id, utc_now_iso

SCHEMA_VERSION = "0.1"

# Callback types for streaming a run.
ControlHandler = Callable[[dict[str, Any]], None]
StreamHandler = Callable[[dict[str, str], str], None]


class BackendError(RuntimeError):
    """Raised when a backend request fails or the process is unavailable."""


class BackendClient:
    """Manage one backend subprocess and its framed stdio conversation."""

    def __init__(self, api_key: str | None = None) -> None:
        """Store launch settings; the process starts in ``start``."""

        self._api_key = api_key
        self._process: subprocess.Popen[bytes] | None = None
        self._session_id: str | None = None
        self._lock = threading.Lock()
        self._observer: Callable[[str, Any], None] | None = None

    def set_observer(self, observer: Callable[[str, Any], None] | None) -> None:
        """Register a hook called for every frame on the wire (for the inspector).

        The observer receives ``("request", payload)`` for each outgoing request,
        ``("control", message)`` for each incoming control message, and
        ``("stream", {"headers", "text"})`` for each incoming stream chunk. It runs
        on the calling worker thread.
        """

        self._observer = observer

    @property
    def session_id(self) -> str | None:
        """Return the active backend session id, if one has been created."""

        return self._session_id

    def start(self) -> None:
        """Launch the backend, verify it is ready, and create one session."""

        repo_root = Path(__file__).resolve().parents[2]
        env = dict(os.environ)
        env["PYTHONPATH"] = str(repo_root / "src")
        self._process = subprocess.Popen(
            [sys.executable, "-m", "aiix.main", "--mode", "stdio"],
            cwd=repo_root,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        self._status_check()
        self._create_session()

    def stop(self) -> None:
        """Stop the session and terminate the backend process cleanly."""

        if self._process is None:
            return

        if self._session_id:
            try:
                self._request(
                    "request.session.stop",
                    {"session_id": self._session_id},
                    stop_when=lambda m: m["type"] in {"signal.session.status", "signal.error"},
                    session_id=self._session_id,
                )
            except Exception:
                # Shutdown should proceed even if the stop request fails.
                pass

        self._process.terminate()
        try:
            self._process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self._process.kill()
            self._process.wait(timeout=5)

    def run_message(
        self,
        content: str,
        on_control: ControlHandler | None = None,
        on_stream: StreamHandler | None = None,
    ) -> str:
        """Send one chat message and stream progress until the final response.

        ``on_control`` is called for each control-plane event (run status, agent
        inference, tool lifecycle, subagent brackets, and the final response).
        ``on_stream`` is called for each tool stdout/stderr chunk. Both run on the
        caller's thread. Returns the final assistant text.
        """

        if not self._session_id:
            raise BackendError("No active session.")

        messages = self._request(
            "request.run.message",
            {"content": content},
            stop_when=lambda m: m["type"] in {"info.run.response", "signal.error"},
            session_id=self._session_id,
            on_control=on_control,
            on_stream=on_stream,
        )
        response = self._find(messages, "info.run.response")
        text = response.get("data", {}).get("content")
        if not isinstance(text, str):
            raise BackendError("Backend did not return a final assistant response.")
        return text

    def set_api_key(self, value: str) -> dict[str, Any]:
        """Store (or clear, when empty) the model API key in the secret store."""

        messages = self._request(
            "request.secret.set",
            {"value": value},
            stop_when=lambda m: m["type"] in {"signal.secret.status", "signal.error"},
        )
        return self._secret_status(messages)

    def load_secret_status(self) -> dict[str, Any]:
        """Ask the backend to load any available key and report its status."""

        messages = self._request(
            "request.secret.status",
            {},
            stop_when=lambda m: m["type"] in {"signal.secret.status", "signal.error"},
        )
        return self._secret_status(messages)

    def _status_check(self) -> None:
        """Verify the backend process is alive and ready."""

        self._request(
            "request.backend.status_check",
            {},
            stop_when=lambda m: m["type"] == "signal.backend.status",
        )

    def _create_session(self) -> None:
        """Create one backend session and remember its id."""

        session_config: dict[str, Any] = {}
        if self._api_key:
            session_config["api_key"] = self._api_key

        messages = self._request(
            "request.session.create",
            {"title": "TUI Session", "session_config": session_config or None},
            stop_when=lambda m: m["type"] in {"signal.session.status", "signal.error"},
        )
        accepted = self._find(messages, "signal.accepted")
        session_id = accepted.get("session_id")
        if not isinstance(session_id, str) or not session_id:
            raise BackendError("Backend did not return a session_id.")
        self._session_id = session_id

    def _request(
        self,
        request_type: str,
        data: dict[str, Any],
        stop_when: Callable[[dict[str, Any]], bool],
        session_id: str | None = None,
        on_control: ControlHandler | None = None,
        on_stream: StreamHandler | None = None,
    ) -> list[dict[str, Any]]:
        """Write one request frame and read frames until ``stop_when`` matches.

        When provided, ``on_control`` and ``on_stream`` are invoked for each control
        message and each stream chunk so callers can render live progress.
        """

        if self._process is None or self._process.stdin is None or self._process.stdout is None:
            raise BackendError("Backend process is not running.")

        request: dict[str, Any] = {
            "schema_version": SCHEMA_VERSION,
            "type": request_type,
            "id": new_message_id("tui"),
            "timestamp": utc_now_iso(),
            "direction": "ui_to_backend",
            "request_id": new_message_id("req"),
            "data": {key: value for key, value in data.items() if value is not None},
        }
        if session_id:
            request["session_id"] = session_id

        with self._lock:
            if self._observer is not None:
                self._observer("request", request)
            write_json_frame(self._process.stdin, request)

            messages: list[dict[str, Any]] = []
            while True:
                frame = read_frame(self._process.stdout)
                if frame is None:
                    raise BackendError(
                        "Backend process exited unexpectedly.\n" + self._read_stderr()
                    )

                if frame.content_type == JSON_CONTENT_TYPE:
                    message = parse_json_frame(frame)
                    messages.append(message)
                    if self._observer is not None:
                        self._observer("control", message)
                    if on_control is not None:
                        on_control(message)
                    if message["type"] == "signal.error":
                        error = message.get("data", {})
                        raise BackendError(str(error.get("message", "Unknown backend error.")))
                    if stop_when(message):
                        return messages
                    continue

                if frame.content_type == TEXT_CONTENT_TYPE:
                    text = parse_text_frame(frame)
                    if self._observer is not None:
                        self._observer("stream", {"headers": frame.headers, "text": text})
                    if on_stream is not None:
                        on_stream(frame.headers, text)
                    continue

                raise BackendError(f"Unsupported frame content type: {frame.content_type}")

    def _read_stderr(self) -> str:
        """Best-effort read of backend stderr for error reporting."""

        if self._process is None or self._process.stderr is None:
            return ""
        try:
            return self._process.stderr.read().decode("utf-8", errors="replace")
        except Exception:
            return ""

    @staticmethod
    def _secret_status(messages: list[dict[str, Any]]) -> dict[str, Any]:
        """Extract the secret status fields from an signal.secret.status message."""

        event = BackendClient._find(messages, "signal.secret.status")
        data = event.get("data", {})
        return {
            "secret_name": data.get("secret_name"),
            "is_set": bool(data.get("is_set")),
            "masked": data.get("masked"),
        }

    @staticmethod
    def _find(messages: list[dict[str, Any]], message_type: str) -> dict[str, Any]:
        """Return the first message of a type or raise a clear error."""

        for message in messages:
            if message["type"] == message_type:
                return message
        raise BackendError(f"Missing expected protocol message: {message_type}")
