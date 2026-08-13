"""Verify backend tool-confirmation pause, approval, rejection, and stale replies."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from aiix.bootstrap import build_orchestrator  # noqa: E402
from aiix.orchestration.event_contract import Event, EventType  # noqa: E402
from aiix.runtime.mock_gateway import MockModelGateway  # noqa: E402
from aiix_interface import EventBus, GatewayClient, InterfaceConfig  # noqa: E402
from aiix_interface.secrets import InMemorySecretStore  # noqa: E402


def _next(bus: EventBus, predicate, timeout: float = 10.0) -> Event:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        item = bus.poll_output(timeout=0.1)
        if isinstance(item, Event) and predicate(item):
            return item
    raise AssertionError("timed out waiting for confirmation event")


def main() -> int:
    old_command = os.environ.get("AIIX_MOCK_STREAM_COMMAND")
    os.environ["AIIX_MOCK_STREAM_COMMAND"] = (
        f'"{sys.executable}" -c "print(\'CONFIRMED_TOOL_RAN\')"'
    )
    try:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            workspace.joinpath("config.json").write_text(
                json.dumps(
                    {
                        "core": {
                            "shell": {"confirm_side_effecting": True},
                        }
                    }
                ),
                encoding="utf-8",
            )
            config = InterfaceConfig.load(workspace=workspace)
            bus = EventBus()
            orchestrator, _ = build_orchestrator(
                model_gateway=MockModelGateway(),
                bus=bus,
            )
            worker = threading.Thread(target=orchestrator.run_forever, daemon=True)
            worker.start()
            client = GatewayClient(config, bus, secret_store=InMemorySecretStore())
            client.init_workspace()
            client.check_status()
            session_id = client.create_session(workspace=str(workspace))

            request_id = client.send_message("run mock stream tool")
            requested = _next(
                bus,
                lambda event: (
                    event.type is EventType.TOOL_CALL_REQUESTED
                    and event.request_id == request_id
                ),
            )
            assert requested.payload.requires_confirmation is True
            signature = requested.payload.signature
            waiting = _next(
                bus,
                lambda event: (
                    event.type is EventType.RUN_STATUS
                    and getattr(event.payload, "status", None) == "waiting_instruction"
                ),
            )
            assert waiting.session_id == session_id
            pending = orchestrator.context.session_service.get_session(
                session_id
            ).recovery_payload["pending_tool_interactions"]
            assert signature in pending

            confirm_request_id = client.confirm_tool(signature, "approve")
            _next(
                bus,
                lambda event: (
                    event.type is EventType.ACCEPTED
                    and event.request_id == confirm_request_id
                ),
            )
            completed = _next(
                bus,
                lambda event: (
                    event.type is EventType.RUN_RESPONSE
                    and event.request_id == request_id
                ),
            )
            assert completed.payload.content == "Mock stream tool finished."
            assert not orchestrator.context.session_service.get_session(
                session_id
            ).recovery_payload["pending_tool_interactions"]

            stale_id = client.confirm_tool(signature, "approve")
            stale = _next(
                bus,
                lambda event: event.type is EventType.ERROR and event.request_id == stale_id,
            )
            assert stale.payload.code == "STALE_TOOL_CONFIRMATION"

            reject_session_id = client.create_session(workspace=str(workspace))
            reject_turn = client.send_message("run mock stream tool")
            reject_requested = _next(
                bus,
                lambda event: (
                    event.type is EventType.TOOL_CALL_REQUESTED
                    and event.request_id == reject_turn
                ),
            )
            reject_id = client.confirm_tool(reject_requested.payload.signature, "reject")
            _next(
                bus,
                lambda event: event.type is EventType.ACCEPTED and event.request_id == reject_id,
            )
            _next(
                bus,
                lambda event: (
                    event.type is EventType.RUN_RESPONSE
                    and event.request_id == reject_turn
                ),
            )
            assert (
                orchestrator.context.session_service.get_session(reject_session_id)
                .recovery_payload["last_tool_interaction"]["status"]
                == "rejected"
            )

            interrupt_session_id = client.create_session(workspace=str(workspace))
            interrupted_turn = client.send_message("run mock stream tool")
            _next(
                bus,
                lambda event: (
                    event.type is EventType.TOOL_CALL_REQUESTED
                    and event.request_id == interrupted_turn
                ),
            )
            client.interrupt_run()
            interrupted = _next(
                bus,
                lambda event: (
                    event.type is EventType.RUN_RESPONSE
                    and event.request_id == interrupted_turn
                ),
            )
            assert interrupted.payload.mode == "interrupted"
            assert not orchestrator.context.session_service.get_session(
                interrupt_session_id
            ).recovery_payload["pending_tool_interactions"]

            bus.close_input()
            worker.join(timeout=5.0)
            assert not worker.is_alive()
    finally:
        if old_command is None:
            os.environ.pop("AIIX_MOCK_STREAM_COMMAND", None)
        else:
            os.environ["AIIX_MOCK_STREAM_COMMAND"] = old_command

    print("tool confirmation pause/resume checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
