"""In-process smoke test for the always-on ApplicationCore.

This drives the core directly (no subprocess) with a gateway that blocks inside
the model call, so the three concurrency behaviors can be observed
deterministically instead of racing on timing:

1. busy       - a second run.message for a busy session gets `signal.busy`.
2. parallel   - a status check is answered while a run is still active.
3. interrupt  - run.stop unwinds the active run to `interrupted`.
"""

from __future__ import annotations

import sys
import threading
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from aiix.application.core import ApplicationCore  # noqa: E402
from aiix.bootstrap import build_application  # noqa: E402
from aiix.domain.protocol import ProtocolMessage, new_message_id, utc_now_iso  # noqa: E402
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
        # Hold the run inside the model call so the driver can observe an active
        # run, then fall through to the normal mock reply once released.
        self._release.wait(timeout=5.0)
        return super().complete_for_session(
            session_config=session_config,
            messages=messages,
            tools=tools,
            system_prompt=system_prompt,
        )


class CollectingChannel:
    """Thread-safe OutputChannel that records every emitted control message."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.control: list[dict] = []
        self.stream: list[tuple[dict, str]] = []

    def send_control(self, message) -> None:
        with self._lock:
            self.control.append(message.to_dict())

    def send_stream(self, headers, content) -> None:
        with self._lock:
            self.stream.append((dict(headers), content))

    def types(self) -> list[str]:
        with self._lock:
            return [message["type"] for message in self.control]

    def wait_for_type(self, message_type: str, timeout: float = 5.0) -> bool:
        deadline = time.time() + timeout
        while time.time() < deadline:
            if message_type in self.types():
                return True
            time.sleep(0.01)
        return False


def _request(request_type: str, data: dict, session_id: str | None = None) -> ProtocolMessage:
    return ProtocolMessage(
        schema_version="0.1",
        type=request_type,
        id=new_message_id("test"),
        timestamp=utc_now_iso(),
        direction="ui_to_backend",
        data=data,
        request_id=new_message_id("req"),
        session_id=session_id,
    )


def main() -> int:
    import tempfile

    with tempfile.TemporaryDirectory() as temp_dir:
        gateway = BlockingGateway()
        context = build_application(Path(temp_dir), model_gateway=gateway)
        channel = CollectingChannel()
        core = ApplicationCore(context, channel)

        try:
            # Create a session up front so triage does not run during the turn.
            core.handle(
                _request(
                    "request.session.create",
                    {"session_config": {"agent_category": "general_assistant"}},
                )
            )
            accepted = next(m for m in channel.control if m["type"] == "signal.accepted")
            session_id = accepted["session_id"]

            # Start a run; the gateway blocks inside the model call.
            core.handle(_request("request.run.message", {"content": "hello"}, session_id))
            assert gateway.wait_until_in_model_call(), "run worker never reached the model call"
            assert channel.wait_for_type("event.run.status"), "no run status emitted"

            # 1. Busy: a second run.message for the same session is refused.
            core.handle(_request("request.run.message", {"content": "again"}, session_id))
            assert channel.wait_for_type("signal.busy"), "expected signal.busy for a busy session"
            print("busy signal: ok")

            # 2. Parallel: a status check is answered while the run is active.
            core.handle(_request("request.backend.status_check", {}))
            assert channel.wait_for_type("event.backend.status"), "status check blocked by active run"
            print("parallel status check: ok")

            # 3. Interrupt: run.stop cancels the active run.
            core.handle(_request("request.run.stop", {}, session_id))
            gateway.release()
            deadline = time.time() + 5.0
            interrupted = False
            while time.time() < deadline:
                statuses = [
                    m["data"].get("status")
                    for m in channel.control
                    if m["type"] == "event.run.status"
                ]
                if "interrupted" in statuses:
                    interrupted = True
                    break
                time.sleep(0.01)
            assert interrupted, "run.stop did not interrupt the active run"
            print("interrupt: ok")

            print("concurrency smoke test passed")
            return 0
        finally:
            core.shutdown()


if __name__ == "__main__":
    raise SystemExit(main())
