"""Shared in-process harness for the interface/CLI smoke tests.

Since the orchestration layer now runs in-process with the frontend (no subprocess,
no stdio), these tests spin up an `Orchestrator` on a thread, share an `EventBus`
with a `GatewayClient` and `InterfaceProtocol`, and drain the client's own inbox on
a background thread that also feeds `client.note_output` — exactly what the CLI's
printer does. That keeps `has_active_work()`/`drain()` behaving as they do in the
real CLI.

Blocking startup (attach, status, create session) drains that inbox directly, so the
background drainer is started only *after* the handshake, never concurrently.
"""

from __future__ import annotations

import os
import threading
import time
from typing import Any, Callable

from aiix.bootstrap import build_orchestrator
from aiix.orchestration.event_bus import EventBus
from aiix.orchestration.ports import InterfaceEndpoint, PortPackage
from aiix_interface import GatewayClient, InterfaceConfig, InterfaceProtocol


class InProcApp:
    """Host an in-process orchestrator + gateway client for tests."""

    def __init__(
        self,
        config: InterfaceConfig,
        secret_store: Any | None = None,
        model_backend: str = "mock",
        model_gateway: Any | None = None,
    ) -> None:
        """Wire the orchestrator, shared IO, and client from one config."""

        os.environ["AIIX_MODEL_BACKEND"] = model_backend
        config.ensure_workspace()
        self.config = config
        self.bus = EventBus()
        self.orchestrator, _ = build_orchestrator(
            model_gateway=model_gateway,
            bus=self.bus,
        )
        self.client = GatewayClient(
            config,
            self.bus,
            secret_store=secret_store,
            core_tool_service=self.orchestrator,
        )
        self.protocol = InterfaceProtocol(self.client)

        self.events: list[PortPackage] = []
        self.streams: list[PortPackage] = []
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._loop = threading.Thread(target=self.orchestrator.run_forever, daemon=True)
        self._drainer: threading.Thread | None = None

    def start(self) -> str:
        """Start the loop, run the blocking handshake, then start the drainer."""

        self._loop.start()
        # Same startup order a real frontend uses: a port of its own first, so the
        # tests exercise the handshake path rather than the pre-handshake fallback.
        self.client.attach()
        self.client.init_workspace()
        # Services exist only after the workspace is established.
        self.context = self.orchestrator.context
        self.client.check_status()
        session_id = self.client.create_session()
        self._drainer = threading.Thread(target=self._drain, daemon=True)
        self._drainer.start()
        return session_id

    def _drain(self) -> None:
        """Drain this frontend's inbox, feeding run tracking like the CLI printer."""

        while not self._stop.is_set():
            item = self.client.inbox.poll(timeout=0.1)
            if item is None:
                continue
            if not isinstance(item, PortPackage):
                continue  # frontend-local chrome
            self.client.note_output(item)
            with self._lock:
                if item.data_type is InterfaceEndpoint.PortDataType.STREAM_CHUNK:
                    self.streams.append(item)
                else:
                    self.events.append(item)

    def types(self) -> list[str]:
        """Return the collected event types in arrival order."""

        with self._lock:
            return [event.data_type.value for event in self.events]

    def wait_for(
        self,
        predicate: Callable[[PortPackage], bool],
        timeout: float = 10.0,
    ) -> bool:
        """Wait until any collected event matches `predicate`."""

        deadline = time.time() + timeout
        while time.time() < deadline:
            with self._lock:
                if any(predicate(event) for event in self.events):
                    return True
            time.sleep(0.02)
        return False

    def wait_for_type(
        self,
        data_type: InterfaceEndpoint.PortDataType,
        timeout: float = 10.0,
    ) -> bool:
        """Wait until an event of the given type is collected."""

        return self.wait_for(lambda package: package.data_type is data_type, timeout)

    def stop(self) -> None:
        """Stop the drainer and the orchestrator loop cleanly."""

        self._stop.set()
        if self._drainer is not None:
            self._drainer.join(timeout=2)
        self.bus.close_input()
        self._loop.join(timeout=5)
