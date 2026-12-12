"""Test the gateway client + orchestrator: instruction and mid-run interrupt.

Drives `GatewayClient` against the in-process `Orchestrator`, with the mock inference
held open by an event, so the run stays active long enough to observe, by draining
the IO output plane:

- an instruction lifecycle when a second message is sent during an active run
- an interrupted run when `interrupt_run()` (emergency plane) lands mid-run and the
  stale inference result is discarded
"""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from aiix.orchestration.ports import InterfaceEndpoint  # noqa: E402
from aiix_interface import InterfaceConfig  # noqa: E402
from inproc_harness import InProcApp  # noqa: E402


def _has(
    app,
    data_type: InterfaceEndpoint.PortDataType,
    **payload_match,
) -> bool:
    with app._lock:  # noqa: SLF001 - test reads the collected events directly
        for event in app.events:
            if event.data_type is not data_type:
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


def _has_request(
    app,
    signature: str,
    data_type: InterfaceEndpoint.PortDataType,
    **payload_match,
) -> bool:
    with app._lock:  # noqa: SLF001 - test reads the collected events directly
        return any(
            event.signature == signature
            and event.data_type is data_type
            and all(
                getattr(event.payload, key, None) == value
                for key, value in payload_match.items()
            )
            for event in app.events
        )


def main() -> int:
    # Hold the run open inside the mock inference so the driver can act mid-run.

    import tempfile

    with tempfile.TemporaryDirectory() as temp_dir:
        os.environ["AIIX_HOME"] = temp_dir
        config = InterfaceConfig.load()
        from paused_gateway import PausedGateway
        gateway = PausedGateway()
        app = InProcApp(config, model_gateway=gateway)
        gateway.release_on_interrupt(app.orchestrator)
        client = app.client
        app.start()
        try:
            client.send_message("slow mock inference")
            assert gateway.inference_started.wait(5), "mock inference did not start"

            session = app.context.session_service.get_session(client.session_id)
            runtime_instruction_id = client.instruct_runtime(
                session.main_runtime_id,
                "generic runtime instruction",
            )
            assert _wait_until(
                lambda: _has_request(
                    app,
                    runtime_instruction_id,
                    InterfaceEndpoint.PortDataType.RUNTIME_CONTROL,
                    action="instruction",
                    status="queued",
                )
            ), "generic runtime instruction was not queued"

            # A second message is queued as an instruction on the active runtime.
            client.send_message("second message while busy")
            assert _wait_until(
                lambda: _has(app, InterfaceEndpoint.PortDataType.AGENT_INSTRUCTION, status="queued")
            ), (
                "expected a queued instruction for the second message"
            )
            print("instruction queued: ok")

            # Interrupt the active run mid-flight.
            client.interrupt_run()
            assert _wait_until(
                lambda: _has(app, InterfaceEndpoint.PortDataType.RUN_RESPONSE, mode="interrupted"), timeout=10.0
            ), "interrupt_run did not interrupt the active run"
            assert _wait_until(
                lambda: _has(app, InterfaceEndpoint.PortDataType.AGENT_INSTRUCTION, status="rejected")
            ), "interrupt did not reject the queued instruction"
            assert _wait_until(
                lambda: _has_request(
                    app,
                    runtime_instruction_id,
                    InterfaceEndpoint.PortDataType.RUNTIME_CONTROL,
                    action="instruction",
                    status="rejected",
                )
            ), "interrupt did not close the generic runtime instruction lifecycle"
            print("interrupt + instruction cleanup: ok")

            assert not _has(app, InterfaceEndpoint.PortDataType.RUN_RESPONSE, content="Mock reply: slow mock inference"), (
                "interrupted run should not have produced its final reply"
            )

            client.drain(timeout=10.0)
            print("interface interrupt test passed")
            return 0
        finally:
            gateway.release.set()
            app.stop()


if __name__ == "__main__":
    raise SystemExit(main())
