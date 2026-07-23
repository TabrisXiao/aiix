"""Shared in-process harness for the interface/CLI smoke tests.

Since the orchestration layer now runs in-process with the frontend (no subprocess,
no stdio), these tests spin up an `Orchestrator` on a thread, share an `InterfaceIO`
with a `GatewayClient`, and drain the output plane on a background thread that also
feeds `client.note_output` — exactly what the CLI's printer does. That keeps
`has_active_work()`/`drain()` behaving as they do in the real CLI.

Blocking startup (status + create session) drains the output plane directly, so the
background drainer is started only *after* the handshake, never concurrently.
"""

from __future__ import annotations

import os
import threading
import time
from typing import Any, Callable

from aiix.bootstrap import build_orchestrator
from aiix.orchestration.io import InterfaceIO
from aiix_interface import GatewayClient, InterfaceConfig


class InProcApp:
    """Host an in-process orchestrator + gateway client for tests."""

    def __init__(
        self,
        config: InterfaceConfig,
        secret_store: Any | None = None,
        model_backend: str = "mock",
    ) -> None:
        """Wire the orchestrator, shared IO, and client from one config."""

        os.environ["AIIX_MODEL_BACKEND"] = model_backend
        config.ensure_workspace()
        self.config = config
        self.io = InterfaceIO()
        self.orchestrator, _, self.context = build_orchestrator(
            data_root=config.sessions_dir, io=self.io
        )
        self.client = GatewayClient(config, self.io, secret_store=secret_store)

        self.events: list[dict[str, Any]] = []
        self.streams: list[dict[str, Any]] = []
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._loop = threading.Thread(target=self.orchestrator.run_forever, daemon=True)
        self._drainer: threading.Thread | None = None

    def start(self) -> str:
        """Start the loop, run the blocking handshake, then start the drainer."""

        self._loop.start()
        self.client.check_status()
        session_id = self.client.create_session()
        self._drainer = threading.Thread(target=self._drain, daemon=True)
        self._drainer.start()
        return session_id

    def _drain(self) -> None:
        """Drain the output plane, feeding run tracking like the CLI printer does."""

        while not self._stop.is_set():
            item = self.io.poll_output(timeout=0.1)
            if item is None:
                continue
            if item.kind == "event":
                self.client.note_output(item.payload)
                with self._lock:
                    self.events.append(item.payload)
            elif item.kind == "stream":
                with self._lock:
                    self.streams.append(item.payload)

    def types(self) -> list[str]:
        """Return the collected event types in arrival order."""

        with self._lock:
            return [event.get("type") for event in self.events]

    def wait_for(self, predicate: Callable[[dict[str, Any]], bool], timeout: float = 10.0) -> bool:
        """Wait until any collected event matches `predicate`."""

        deadline = time.time() + timeout
        while time.time() < deadline:
            with self._lock:
                if any(predicate(event) for event in self.events):
                    return True
            time.sleep(0.02)
        return False

    def wait_for_type(self, message_type: str, timeout: float = 10.0) -> bool:
        """Wait until an event of the given type is collected."""

        return self.wait_for(lambda event: event.get("type") == message_type, timeout)

    def stop(self) -> None:
        """Stop the drainer and the orchestrator loop cleanly."""

        self._stop.set()
        if self._drainer is not None:
            self._drainer.join(timeout=2)
        self.io.close_input()
        self._loop.join(timeout=5)
