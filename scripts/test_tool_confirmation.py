"""Verify backend tool-confirmation pause, approval, rejection, and stale replies."""

from __future__ import annotations

import faulthandler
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
from aiix.orchestration.ports import InterfaceEndpoint, PortPackage  # noqa: E402
from aiix.runtime.mock_gateway import MockModelGateway  # noqa: E402
from aiix_test.replay_producer import ReplayProducer  # noqa: E402
from aiix_interface import EventBus, GatewayClient, InterfaceConfig  # noqa: E402
from aiix_interface.secrets import InMemorySecretStore  # noqa: E402


def _next(inbox, predicate, timeout: float = 10.0) -> PortPackage:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        item = inbox.poll(timeout=0.1)
        if isinstance(item, PortPackage) and predicate(item):
            return item
    raise AssertionError("timed out waiting for confirmation event")


def _test_last_frontend_leaving_releases_a_paused_agent() -> None:
    """A paused agent must not wait forever on a frontend that has gone.

    Confirmation is the one request where a *runtime* blocks on a human. Detaching the
    last port removes everyone who could answer, so the wait can never end — the same
    unbounded wait an undeliverable response used to cause, and just as invisible: the
    turn simply never finishes.

    A rejection is a bad answer. No answer is worse.
    """

    with tempfile.TemporaryDirectory() as temp_dir:
        workspace = Path(temp_dir)
        (workspace / "config.json").write_text(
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
        orchestrator, _bus = build_orchestrator(
            model_gateway=MockModelGateway(),
            bus=bus,
        )
        worker = threading.Thread(target=orchestrator.run_forever, daemon=True)
        worker.start()
        client = GatewayClient(
            config,
            bus,
            secret_store=InMemorySecretStore(),
            core_tool_service=orchestrator,
        )
        interface_id = client.attach()
        client.init_workspace()
        client.create_session(workspace=str(workspace))

        signature = client.send_message("run mock stream tool")
        # Wait until the agent is genuinely parked on the decision, not merely asked.
        _next(
            client.inbox,
            lambda event: (
                event.data_type is InterfaceEndpoint.PortDataType.RUN_STATUS
                and getattr(event.payload, "status", "") == "waiting_instruction"
            ),
        )

        # The only frontend leaves without answering.
        assert orchestrator.detach_interface(interface_id) is True

        # Checked on the backend, not through the client: having detached, this
        # frontend is addressed by nobody and would observe nothing either way. What
        # matters is that the *agent* stops waiting.
        session = orchestrator.context.session_service.get_session(client.session_id)
        child = next(a for a in session.agents.values() if a.agent_area == "operator")
        agent_runtime = orchestrator.context.runtime_registry.get(child.runtime_id)
        assert agent_runtime is not None
        try:
            deadline = time.monotonic() + 10.0
            while (
                time.monotonic() < deadline
                and agent_runtime.check_status().active_operations
            ):
                time.sleep(0.05)
            assert not agent_runtime.check_status().active_operations, (
                "the agent is still parked on a confirmation nobody can answer"
            )
            _ = signature
        finally:
            # Torn down even on failure. Without this a regression *hangs* rather than
            # failing: the agent stays parked, its thread keeps the process alive, and
            # what should be one red test becomes a wedged suite and a thread dump.
            orchestrator._cancel_pending_confirmations("test teardown")  # noqa: SLF001
            bus.close_input()
            worker.join(timeout=5.0)
            orchestrator.stop()

    print("losing the last frontend releases a paused agent: ok")

def main() -> int:
    # A confirmation-required call parks a worker thread. If anything here stops
    # answering, that thread never returns and the run hangs instead of failing --
    # the failure mode this whole area is prone to, and the one that costs a thread
    # dump to diagnose. The watchdog *is* the thread dump, taken automatically: a
    # normal run finishes in seconds, so this only ever fires on a real stall, and it
    # names the blocked frame on the way out.
    faulthandler.dump_traceback_later(60, exit=True)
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
            orchestrator, _bus = build_orchestrator(
                model_gateway=MockModelGateway(),
                bus=bus,
            )
            worker = threading.Thread(target=orchestrator.run_forever, daemon=True)
            worker.start()
            client = GatewayClient(
                config,
                bus,
                secret_store=InMemorySecretStore(),
                core_tool_service=orchestrator,
            )
            # A port of its own first: replies have nowhere else to go.
            client.attach()
            client.init_workspace()
            session_id = client.create_session(workspace=str(workspace))

            lifecycle_signature = client.send_message("run mock stream tool")
            requested = _next(
                client.inbox,
                lambda event: (
                    event.data_type is InterfaceEndpoint.PortDataType.TOOL_CALL_REQUESTED
                    and event.payload.tool_name == "shell_command"
                ),
            )
            assert requested.payload.requires_confirmation is True
            signature = requested.payload.signature
            waiting = _next(
                client.inbox,
                lambda event: (
                    event.data_type is InterfaceEndpoint.PortDataType.RUN_STATUS
                    and getattr(event.payload, "status", None) == "waiting_instruction"
                ),
            )
            assert waiting.session_id == session_id
            pending = orchestrator.context.session_service.get_session(
                session_id
            ).recovery_payload["pending_tool_interactions"]
            assert signature in pending

            confirm_signature = client.confirm_tool(signature, "approve")
            _next(
                client.inbox,
                lambda event: (
                    event.data_type is InterfaceEndpoint.PortDataType.ACCEPTED
                    and event.signature == confirm_signature
                ),
            )
            completed = _next(
                client.inbox,
                lambda event: (
                    event.data_type is InterfaceEndpoint.PortDataType.RUN_RESPONSE
                    and event.payload.mode == "final"
                ),
            )
            assert completed.payload.content == "Mock stream tool finished."
            assert not orchestrator.context.session_service.get_session(
                session_id
            ).recovery_payload["pending_tool_interactions"]

            stale_id = client.confirm_tool(signature, "approve")
            stale = _next(
                client.inbox,
                lambda event: event.data_type is InterfaceEndpoint.PortDataType.ERROR and event.signature == stale_id,
            )
            assert stale.payload.code == "STALE_TOOL_CONFIRMATION"

            reject_session_id = client.create_session(workspace=str(workspace))
            reject_turn = client.send_message("run mock stream tool")
            reject_requested = _next(
                client.inbox,
                lambda event: (
                    event.data_type is InterfaceEndpoint.PortDataType.TOOL_CALL_REQUESTED
                    and event.payload.tool_name == "shell_command"
                ),
            )
            rejection_reason = "Use a read-only alternative instead."
            reject_id = client.confirm_tool(
                reject_requested.payload.signature,
                "reject",
                rejection_reason,
            )
            _next(
                client.inbox,
                lambda event: event.data_type is InterfaceEndpoint.PortDataType.ACCEPTED and event.signature == reject_id,
            )
            _next(
                client.inbox,
                lambda event: (
                    event.data_type is InterfaceEndpoint.PortDataType.RUN_RESPONSE
                    and event.payload.mode == "final"
                ),
            )
            rejected_session = orchestrator.context.session_service.get_session(
                reject_session_id
            )
            last_interaction = rejected_session.recovery_payload[
                "last_tool_interaction"
            ]
            assert last_interaction["status"] == "rejected"
            assert last_interaction["message"] == rejection_reason
            rejected_messages = next(a.messages for a in rejected_session.agents.values()
                                     if a.agent_area == "operator")
            tool_result_index = next(
                index
                for index, message in enumerate(rejected_messages)
                if message.kind == "tool_result"
                and message.sys.parent_id == reject_requested.payload.signature
            )
            tool_result = json.loads(rejected_messages[tool_result_index].content)
            assert tool_result["error"] == "User rejected the tool call request."
            rejection_message = rejected_messages[tool_result_index + 1]
            assert rejection_message.role == "user"
            assert rejection_message.origin == "user_rejection"
            assert rejection_message.content == rejection_reason
            assert rejection_message.sys.parent_id == reject_requested.payload.signature

            replay = ReplayProducer.from_session(
                rejected_session,
                "rejected_tool_reason",
            )
            assert [action["content"] for action in replay["actions"]] == [
                "run mock stream tool"
            ]

            interrupt_session_id = client.create_session(workspace=str(workspace))
            interrupted_turn = client.send_message("run mock stream tool")
            _next(
                client.inbox,
                lambda event: (
                    event.data_type is InterfaceEndpoint.PortDataType.TOOL_CALL_REQUESTED
                    and event.payload.tool_name == "shell_command"
                ),
            )
            session = orchestrator.context.session_service.get_session(interrupt_session_id)
            child = next(a for a in session.agents.values() if a.agent_area == "operator")
            client.cancel_runtime(child.runtime_id)
            _next(client.inbox, lambda event: event.data_type is InterfaceEndpoint.PortDataType.SUBAGENT_FAILED)
            assert not orchestrator.context.session_service.get_session(
                interrupt_session_id
            ).recovery_payload["pending_tool_interactions"]

            bus.close_input()
            worker.join(timeout=5.0)
            assert not worker.is_alive()
    finally:
        # Released even when an assertion fails. A confirmation-required call parks a
        # worker thread; if the test dies before answering it, that thread keeps the
        # process alive and a red test becomes a hung run diagnosed with a thread dump.
        try:
            orchestrator._cancel_pending_confirmations("test teardown")  # noqa: SLF001
            bus.close_input()
            orchestrator.stop()
        except Exception:  # noqa: BLE001
            pass
        if old_command is None:
            os.environ.pop("AIIX_MOCK_STREAM_COMMAND", None)
        else:
            os.environ["AIIX_MOCK_STREAM_COMMAND"] = old_command

    _test_last_frontend_leaving_releases_a_paused_agent()

    faulthandler.cancel_dump_traceback_later()
    print("tool confirmation pause/resume checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
