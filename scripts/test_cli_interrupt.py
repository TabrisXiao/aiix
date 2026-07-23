"""Test the interface-protocol layer: busy reply and mid-run interrupt.

Drives `InterfaceProtocol` (the shared CLI/TUI core) directly against a real
backend subprocess whose shell tool is made slow, so the run stays active long
enough to observe, by draining the IO output queue:

- `signal.busy` when a second message is sent during an active run
- an interrupted run when `interrupt_run()` lands mid-run
"""

from __future__ import annotations

import os
import sys
import threading
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from aiix_interface import InterfaceConfig, InterfaceProtocol  # noqa: E402


class OutputCollector:
    """Drain the protocol's IO output queue on a thread and record events."""

    def __init__(self, io) -> None:
        self._io = io
        self._lock = threading.Lock()
        self.events: list[dict] = []
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(timeout=2)

    def _loop(self) -> None:
        while not self._stop.is_set():
            item = self._io.poll_output(timeout=0.1)
            if item is None:
                continue
            if item.kind == "event":
                with self._lock:
                    self.events.append(item.payload)

    def has(self, message_type: str, **data_match) -> bool:
        with self._lock:
            for message in self.events:
                if message.get("type") != message_type:
                    continue
                data = message.get("data", {})
                if all(data.get(key) == value for key, value in data_match.items()):
                    return True
        return False


def _wait_until(predicate, timeout: float = 10.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return False


def main() -> int:
    os.environ["AIIX_MODEL_BACKEND"] = "mock"
    # Hold the run open inside the shell tool so the driver can act mid-run.
    os.environ["AIIX_MOCK_STREAM_COMMAND"] = (
        f'"{sys.executable}" -c "import time; time.sleep(4)"'
    )

    import tempfile

    with tempfile.TemporaryDirectory() as temp_dir:
        os.environ["AIIX_HOME"] = temp_dir
        config = InterfaceConfig.load()
        protocol = InterfaceProtocol(config)
        collector = OutputCollector(protocol.io)
        collector.start()
        protocol.start()
        try:
            protocol.check_status()
            protocol.create_session()

            # Start a run; the shell tool holds it active for ~4s.
            protocol.send_message("run mock stream tool")
            assert _wait_until(
                lambda: protocol.active_run_request_id is not None
            ), "backend never reported an active run"

            # A second message while busy must come back as signal.busy.
            protocol.send_message("second message while busy")
            assert _wait_until(lambda: collector.has("signal.busy")), (
                "expected signal.busy for the second message"
            )
            print("interface busy reply: ok")

            # Interrupt the active run mid-flight.
            protocol.interrupt_run()
            assert _wait_until(
                lambda: collector.has("event.run.status", status="interrupted"), timeout=10.0
            ), "interrupt_run did not interrupt the active run"
            print("interface interrupt: ok")

            assert not collector.has("event.run.response", content="Mock stream tool finished."), (
                "interrupted run should not have produced its final reply"
            )

            protocol.drain(timeout=10.0)
            print("interface interrupt test passed")
            return 0
        finally:
            collector.stop()
            protocol.stop()


if __name__ == "__main__":
    raise SystemExit(main())
