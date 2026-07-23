"""In-process smoke test for the always-on Orchestrator.

This drives the orchestrator directly through its `InterfaceIO` (no transport) with
a gateway that blocks inside the model call, so the three concurrency behaviors can
be observed deterministically instead of racing on timing:

1. busy       - a second run.message for a busy session gets `signal.busy`.
2. parallel   - a status check is answered while a run is still active.
3. interrupt  - run.stop (emergency plane) unwinds the active run to `interrupted`.
"""

from __future__ import annotations

import sys
import threading
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from aiix.bootstrap import build_orchestrator  # noqa: E402
from aiix.domain.protocol import new_message_id, utc_now_iso  # noqa: E402
from aiix.runtime.mock_gateway import MockModelGateway  # noqa: E402


class BlockingGateway(MockModelGateway):
    """Mock gateway that blocks the model call until explicitly released."""

    def __init__(self) -> None:
        self._entered = threading.Event()
        self._release = threading.Event()

    def wait_until_in_model_call(self, timeout: float = 5.0) -> bool:
        return self._entered.wait(timeout=timeout)

    def release(self) -> None:
        self._release.set()

    def complete_for_session(self, session_config, messages, tools, system_prompt=None):
        self._entered.set()
        self._release.wait(timeout=5.0)
        return super().complete_for_session(
            session_config=session_config,
            messages=messages,
            tools=tools,
            system_prompt=system_prompt,
        )


def _request(io, request_type: str, data: dict, session_id: str | None = None, *, emergency=False):
    envelope = {
        "schema_version": "0.1",
        "type": request_type,
        "id": new_message_id("test"),
        "timestamp": utc_now_iso(),
        "direction": "ui_to_backend",
        "data": data,
        "request_id": new_message_id("req"),
        "source": "frontend",
    }
    if session_id:
        envelope["session_id"] = session_id
    if emergency:
        io.put_emergency(envelope)
    else:
        io.put_input(envelope)
    return envelope


class Collector:
    """Drain the output plane on a thread and record every control message."""

    def __init__(self, io) -> None:
        self._io = io
        self._lock = threading.Lock()
        self.control: list[dict] = []
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def _loop(self) -> None:
        while not self._stop.is_set():
            item = self._io.poll_output(timeout=0.1)
            if item is not None and item.kind == "event":
                with self._lock:
                    self.control.append(item.payload)

    def types(self) -> list[str]:
        with self._lock:
            return [m.get("type") for m in self.control]

    def wait_for_type(self, message_type: str, timeout: float = 5.0) -> bool:
        deadline = time.time() + timeout
        while time.time() < deadline:
            if message_type in self.types():
                return True
            time.sleep(0.01)
        return False

    def wait_for_summary(self, summary: str, timeout: float = 5.0) -> bool:
        deadline = time.time() + timeout
        while time.time() < deadline:
            with self._lock:
                for m in self.control:
                    if m.get("data", {}).get("summary") == summary:
                        return True
            time.sleep(0.01)
        return False

    def statuses(self) -> list[str]:
        with self._lock:
            return [
                m.get("data", {}).get("status")
                for m in self.control
                if m.get("type") == "event.run.status"
            ]

    def find_session_id(self) -> str:
        with self._lock:
            for m in self.control:
                if m.get("type") == "signal.accepted" and m.get("session_id"):
                    return m["session_id"]
        raise AssertionError("no accepted session id observed")

    def stop(self) -> None:
        self._stop.set()


def main() -> int:
    import tempfile

    with tempfile.TemporaryDirectory() as temp_dir:
        gateway = BlockingGateway()
        orchestrator, io, _ = build_orchestrator(Path(temp_dir), model_gateway=gateway)
        collector = Collector(io)
        loop = threading.Thread(target=orchestrator.run_forever, name="orch", daemon=True)
        loop.start()

        try:
            _request(io, "request.session.create", {"session_config": {"agent_category": "general_assistant"}})
            assert collector.wait_for_type("event.session.status"), "session was not created"
            session_id = collector.find_session_id()

            _request(io, "request.run.message", {"content": "hello"}, session_id)
            assert gateway.wait_until_in_model_call(), "run worker never reached the model call"
            assert collector.wait_for_type("event.run.status"), "no run status emitted"

            # 1. Busy: a second run.message for the same session is refused.
            _request(io, "request.run.message", {"content": "again"}, session_id)
            assert collector.wait_for_type("signal.busy"), "expected signal.busy for a busy session"
            print("busy signal: ok")

            # 2. Parallel: a status check is answered while the run is active.
            _request(io, "request.backend.status_check", {})
            assert collector.wait_for_type("event.backend.status"), "status check blocked by active run"
            print("parallel status check: ok")

            # 3. Interrupt: run.stop on the emergency plane cancels the active run.
            # Wait for the stop to be acknowledged (token cancelled) before releasing
            # the model call, so the run reliably unwinds at its next checkpoint.
            _request(io, "request.run.stop", {}, session_id, emergency=True)
            assert collector.wait_for_summary("Run interrupt requested."), "run.stop was not accepted"
            gateway.release()
            deadline = time.time() + 5.0
            interrupted = False
            while time.time() < deadline:
                if "interrupted" in collector.statuses():
                    interrupted = True
                    break
                time.sleep(0.01)
            assert interrupted, "run.stop did not interrupt the active run"
            print("interrupt: ok")

            print("concurrency smoke test passed")
            return 0
        finally:
            collector.stop()
            io.close_input()
            loop.join(timeout=5)


if __name__ == "__main__":
    raise SystemExit(main())
