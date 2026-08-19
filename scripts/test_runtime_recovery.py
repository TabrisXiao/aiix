"""Verify orphaned runtime reconciliation and stable-host rehydration."""

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from aiix.bootstrap import build_application, build_orchestrator  # noqa: E402
from aiix.domain.models import RuntimeRecord  # noqa: E402
from aiix.domain.protocol import utc_now_iso  # noqa: E402
from aiix.orchestration.event_contract import (  # noqa: E402
    Event,
    EventType,
    Source,
    WorkspaceInit,
)
from aiix.runtime.mock_gateway import MockModelGateway  # noqa: E402
from aiix.runtime.tool_gateway import DisabledToolGateway  # noqa: E402


def _record(
    runtime_id: str,
    runtime_kind: str,
    session_id: str,
    status: str,
    *,
    parent_runtime_id: str | None = None,
    signature: str | None = None,
) -> RuntimeRecord:
    timestamp = utc_now_iso()
    return RuntimeRecord(
        runtime_id=runtime_id,
        runtime_kind=runtime_kind,
        session_id=session_id,
        parent_runtime_id=parent_runtime_id,
        signature=signature,
        status=status,
        created_at=timestamp,
        updated_at=timestamp,
    )


def main() -> int:
    with tempfile.TemporaryDirectory() as temp_dir:
        root = Path(temp_dir)
        crashed_app = build_application(
            data_root=root,
            model_gateway=MockModelGateway(),
            tool_gateway=DisabledToolGateway(),
        )
        session = crashed_app.session_service.create_session("recover runtimes")
        child = crashed_app.session_service.create_agent(
            session.session_id,
            agent_type="coding_engineer",
            parent_runtime_id=session.main_runtime_id,
            task_name="unfinished delegated work",
        )
        job_runtime_id = "runtime_job_recovery"
        session = crashed_app.session_service.get_session(session.session_id)
        session.runtime_ids.append(job_runtime_id)
        crashed_app.storage.sessions.save(session)
        direct_call = crashed_app.session_service.start_command_tool_call(
            session.session_id,
            runtime_id=session.main_runtime_id,
            tool_name="shell_command",
            arguments={"command": "echo unfinished"},
        )

        crashed_app.storage.runtimes.save(
            _record(
                session.main_runtime_id,
                "agent",
                session.session_id,
                "running",
            )
        )
        crashed_app.storage.runtimes.save(
            _record(
                session.tool_runtime_id,
                "standby_tool",
                session.session_id,
                "idle",
            )
        )
        crashed_app.storage.runtimes.save(
            _record(
                child.runtime_id,
                "subagent",
                session.session_id,
                "running",
                parent_runtime_id=session.main_runtime_id,
                signature="sig_subagent_recovery",
            )
        )
        crashed_app.storage.runtimes.save(
            _record(
                job_runtime_id,
                "job",
                session.session_id,
                "running",
                parent_runtime_id=session.main_runtime_id,
                signature="sig_job_recovery",
            )
        )

        stopped = crashed_app.session_service.create_session("stopped session")
        crashed_app.session_service.touch_session(stopped.session_id, status="stopped")
        crashed_app.storage.runtimes.save(
            _record(
                stopped.main_runtime_id,
                "agent",
                stopped.session_id,
                "running",
            )
        )
        crashed_app.storage.runtimes.save(
            _record(
                stopped.tool_runtime_id,
                "standby_tool",
                stopped.session_id,
                "idle",
            )
        )

        # No live RuntimeObject owns these records, which simulates an unclean
        # process exit without needing to leave test threads behind.
        crashed_app.stop()

        orchestrator, bus = build_orchestrator(model_gateway=MockModelGateway())
        orchestrator.handle(
            Event(
                type=EventType.WORKSPACE_INIT,
                source=Source.FRONTEND,
                payload=WorkspaceInit(path=str(root)),
                request_id="req_runtime_recovery",
            )
        )
        context = orchestrator.context
        assert context is not None
        report = context.runtime_registry.startup_reconciliation
        entries = {entry.runtime_id: entry for entry in report.entries}
        assert set(entries) == {
            session.main_runtime_id,
            session.tool_runtime_id,
            child.runtime_id,
            job_runtime_id,
            stopped.main_runtime_id,
            stopped.tool_runtime_id,
        }
        assert entries[session.main_runtime_id].previous_status == "running"
        assert entries[session.main_runtime_id].action == "reset_host"
        assert entries[child.runtime_id].action == "mark_lost"

        main_runtime = context.runtime_registry.get(session.main_runtime_id)
        tool_runtime = context.runtime_registry.get(session.tool_runtime_id)
        assert main_runtime is not None and main_runtime.check_status().status == "idle"
        assert tool_runtime is not None and tool_runtime.check_status().status == "idle"
        assert context.runtime_registry.get(child.runtime_id) is None
        assert context.runtime_registry.get(job_runtime_id) is None
        assert context.runtime_registry.snapshot(child.runtime_id).status == "lost"
        assert context.runtime_registry.snapshot(job_runtime_id).status == "lost"

        # Background work that did not survive the restart reports a final `lost`
        # outcome into its parent's transcript, so the agent stops waiting on work
        # that will never report. It is recorded without waking anyone: startup must
        # not fire an unsolicited inference for every affected session.
        parent_messages = context.session_service.list_messages(
            session.session_id, session.main_runtime_id
        )
        lost_reports = [
            message
            for message in parent_messages
            if "Background work lost" in message.content
        ]
        assert {
            json.loads(message.content.split("\n", 1)[1])["runtime_id"]
            for message in lost_reports
        } == {child.runtime_id, job_runtime_id}
        assert all(message.role == "user" for message in lost_reports)
        assert main_runtime.check_status().status == "idle"
        assert not main_runtime.check_status().pending_instructions

        # Building an application does not recover. A read-only diagnostic build over
        # a live workspace used to need `recover_runtimes=False` to avoid declaring
        # the running application's runtimes lost; now there is no flag to forget,
        # because only the Orchestrator recovers.
        observer = build_application(
            data_root=root,
            model_gateway=MockModelGateway(),
            tool_gateway=DisabledToolGateway(),
        )
        try:
            assert observer.runtime_registry.startup_reconciliation.count == 0, (
                "building an application must not reconcile runtimes"
            )
        finally:
            observer.stop()

        # A stopped session stays stopped; recovery does not silently resurrect
        # its stable runtime hosts.
        assert context.runtime_registry.get(stopped.main_runtime_id) is None
        assert context.runtime_registry.get(stopped.tool_runtime_id) is None
        assert context.runtime_registry.snapshot(stopped.main_runtime_id).status == "lost"

        recovered = context.session_service.get_session(session.session_id)
        recovery = recovered.recovery_payload["runtime_reconciliation"]
        recovered_ids = {
            item["runtime_id"] for item in recovery["runtimes"]
        }
        assert recovered_ids == {
            session.main_runtime_id,
            session.tool_runtime_id,
            child.runtime_id,
            job_runtime_id,
        }
        main_recovery = recovered.agents[session.main_runtime_id].metadata[
            "runtime_recovery"
        ]
        child_recovery = recovered.agents[child.runtime_id].metadata[
            "runtime_recovery"
        ]
        assert main_recovery["execution_status"] == "interrupted"
        assert child_recovery["execution_status"] == "interrupted"
        command = next(
            item
            for item in recovered.command_tool_calls
            if item.command_call_id == direct_call.command_call_id
        )
        assert command.status == "interrupted"
        assert command.result is not None and command.result["success"] is False

        # Workspace readiness is emitted only after reconciliation and host
        # rehydration both finish.
        output_types: list[EventType] = []
        while (event := bus.poll_output(timeout=0.01)) is not None:
            output_types.append(event.type)
        assert EventType.ACCEPTED in output_types
        assert EventType.WORKSPACE_STATUS in output_types

        orchestrator.stop()

    print("runtime crash reconciliation checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
