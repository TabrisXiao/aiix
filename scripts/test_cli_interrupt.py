"""Test the gateway client + orchestrator: busy reply and mid-run interrupt.

Drives `GatewayClient` against the in-process `Orchestrator`, with the shell tool
made slow (a 4s sleep), so the run stays active long enough to observe, by draining
the IO output plane:

- `signal.busy` when a second message is sent during an active run
- an interrupted run when `interrupt_run()` (emergency plane) lands mid-run and the
  live shell subprocess is killed by the shared cancellation token
"""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from aiix.orchestration.event_contract import EventType  # noqa: E402
from aiix_interface import InterfaceConfig  # noqa: E402
from inproc_harness import InProcApp  # noqa: E402


def _has(app, event_type: EventType, **payload_match) -> bool:
    with app._lock:  # noqa: SLF001 - test reads the collected events directly
        for event in app.events:
            if event.type is not event_type:
                continue
            if all(
                getattr(event.payload, key, None) == value
                for key, value in payload_match.items()
            ):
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
    # Hold the run open inside the shell tool so the driver can act mid-run.
    os.environ["AIIX_MOCK_STREAM_COMMAND"] = (
        f'"{sys.executable}" -c "import time; time.sleep(4)"'
    )

    import tempfile

    with tempfile.TemporaryDirectory() as temp_dir:
        os.environ["AIIX_HOME"] = temp_dir
        config = InterfaceConfig.load()
        app = InProcApp(config)
        client = app.client
        app.start()
        try:
            # Start a run; the shell tool holds it active for ~4s.
            client.send_message("run mock stream tool")
            assert _wait_until(
                lambda: _has(app, EventType.RUN_STATUS, status="running")
            ), "orchestrator never reported an active run"

            # A second message while busy must come back as signal.busy.
            client.send_message("second message while busy")
            assert _wait_until(lambda: _has(app, EventType.BUSY)), (
                "expected signal.busy for the second message"
            )
            print("busy reply: ok")

            # Interrupt the active run mid-flight; the shell subprocess is killed.
            client.interrupt_run()
            assert _wait_until(
                lambda: _has(app, EventType.RUN_STATUS, status="interrupted"), timeout=10.0
            ), "interrupt_run did not interrupt the active run"
            print("interrupt + shell kill: ok")

            assert not _has(app, EventType.RUN_RESPONSE, content="Mock stream tool finished."), (
                "interrupted run should not have produced its final reply"
            )

            client.drain(timeout=10.0)
            print("interface interrupt test passed")
            return 0
        finally:
            app.stop()


if __name__ == "__main__":
    raise SystemExit(main())
