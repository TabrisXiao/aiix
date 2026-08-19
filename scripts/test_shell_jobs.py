"""Verify durable detached shell jobs, restart reattachment, logs, and cancel."""

from __future__ import annotations

import os
import sys
import tempfile
import threading
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from aiix.bootstrap import build_orchestrator  # noqa: E402
from aiix.orchestration.event_contract import (  # noqa: E402
    Event,
    EventType,
    Source,
    WorkspaceInit,
)
from aiix.runtime.mock_gateway import MockModelGateway  # noqa: E402
from aiix.runtime.shell_tool import (  # noqa: E402
    SHELL_JOB_CANCEL_NAME,
    SHELL_JOB_READ_NAME,
    SHELL_JOB_STATUS_NAME,
    SHELL_JOB_WAIT_NAME,
    SHELL_TOOL_NAME,
)
from aiix.runtime.tool_registry import ToolExecutionContext  # noqa: E402


def _context(session, signature: str, app=None) -> ToolExecutionContext:
    """Build the context a tool sees, including the conduit the real caller passes.

    The conduit matters: a detached job is started by creating a job runtime through
    it and sending the work by id. Omitting it here would silently exercise a
    different path than production takes.
    """

    conduit = None
    if app is not None:
        tool_runtime = app.runtime_registry.get(session.tool_runtime_id)
        conduit = tool_runtime.conduit if tool_runtime is not None else None
    return ToolExecutionContext(
        signature=signature,
        session_id=session.session_id,
        turn_signature=f"turn_{signature}",
        workspace=session.agents[session.main_runtime_id].workspace,
        runtime_id=session.tool_runtime_id,
        source_runtime_id=session.main_runtime_id,
        conduit=conduit,
    )


def _wait_until(predicate, timeout: float = 10.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return False


def _build_over(root: Path):
    """Build a real orchestrator over `root`; return its bus, loop, and context.

    Not `build_application` directly: only the orchestrator can mint port conduits,
    and without one every runtime holds `conduit=None`, so a detached job would fall
    back to a path production never takes. The test has to exercise what ships.
    """

    orchestrator, bus = build_orchestrator(model_gateway=MockModelGateway())
    loop = threading.Thread(target=orchestrator.run_forever, daemon=True)
    loop.start()
    bus.submit(
        Event(
            type=EventType.WORKSPACE_INIT,
            source=Source.FRONTEND,
            payload=WorkspaceInit(path=str(root)),
        )
    )
    deadline = time.monotonic() + 20.0
    while time.monotonic() < deadline:
        item = bus.poll_output(timeout=0.1)
        if isinstance(item, Event) and item.type is EventType.WORKSPACE_STATUS:
            break
    else:
        raise AssertionError("workspace never initialized")
    context = orchestrator.context
    assert context is not None, "workspace init did not produce a context"
    return orchestrator, bus, loop, context


def _session_with_runtimes(orchestrator, context, name: str, root: Path):
    """Create a session *and* its host runtimes, the way the orchestrator would.

    `create_session` only writes the session record. Workspace init rehydrates hosts
    for sessions that already exist, so one created afterwards has none -- and without
    a tool runtime there is no conduit, which is what a detached job needs to ask for
    a job runtime.
    """

    session = context.session_service.create_session(name, workspace=str(root))
    orchestrator._ensure_session_runtimes(session.session_id)  # noqa: SLF001
    return context.session_service.get_session(session.session_id)


def main() -> int:
    with tempfile.TemporaryDirectory() as temp_dir:
        root = Path(temp_dir)
        orchestrator, orchestrator_bus, loop, app = _build_over(root)
        session = _session_with_runtimes(orchestrator, app, "durable jobs", root)
        definitions = {
            definition.name: definition
            for definition in app.exec_tool_registry.list_definitions()
        }
        assert {
            SHELL_TOOL_NAME,
            SHELL_JOB_STATUS_NAME,
            SHELL_JOB_WAIT_NAME,
            SHELL_JOB_READ_NAME,
            SHELL_JOB_CANCEL_NAME,
        } <= definitions.keys()
        assert definitions[SHELL_TOOL_NAME].concurrency_class == "parallel"

        foreground_command = (
            f'"{sys.executable}" -c "import time; '
            "print('FOREGROUND_START', flush=True); time.sleep(0.35); "
            "print('FOREGROUND_DONE')\""
        )
        foreground_started_at = time.monotonic()
        foreground = app.exec_tool_registry.call(
            SHELL_TOOL_NAME,
            {"command": foreground_command, "mode": "foreground"},
            _context(session, "sig_foreground_job", app),
        )
        foreground_elapsed = time.monotonic() - foreground_started_at
        assert foreground.success, foreground.error
        assert foreground.output["status"] == "succeeded"
        assert "FOREGROUND_DONE" in str(foreground.output["stdout"])
        assert foreground_elapsed >= 0.25, (
            "foreground shell returned before its command reached a terminal state"
        )

        if os.name == "nt":
            multiline_command = (
                "@echo off\n"
                "for /L %%i in (1,1,2) do (\n"
                "  echo MULTILINE_%%i\n"
                "  powershell -NoProfile -Command "
                '"Start-Sleep -Milliseconds 150"\n'
                ")"
            )
            multiline_started_at = time.monotonic()
            multiline = app.exec_tool_registry.call(
                SHELL_TOOL_NAME,
                {"command": multiline_command, "mode": "foreground"},
                _context(session, "sig_multiline_foreground_job"),
            )
            multiline_elapsed = time.monotonic() - multiline_started_at
            assert multiline.success, multiline.error
            assert "MULTILINE_1" in str(multiline.output["stdout"])
            assert "MULTILINE_2" in str(multiline.output["stdout"])
            assert multiline_elapsed >= 0.2, (
                "multiline cmd block returned without executing its body"
            )

            timeout_failure = app.exec_tool_registry.call(
                SHELL_TOOL_NAME,
                {
                    "command": (
                        "for /L %i in (1,1,2) do @echo %time% "
                        "& timeout /t 1 > nul"
                    ),
                    "mode": "foreground",
                },
                _context(session, "sig_stdin_disabled_error"),
            )
            assert not timeout_failure.success
            assert "Input redirection is not supported" in str(
                timeout_failure.output["stderr"]
            )
            assert "noninteractive standard input" in str(timeout_failure.error)
            assert "not caused by stdout redirection" in str(timeout_failure.error)
            assert "PowerShell Start-Sleep" in str(timeout_failure.error)
            assert "noninteractive standard input" in str(
                timeout_failure.output["diagnostic"]
            )

        command = (
            f'"{sys.executable}" -c "import time; '
            "print('JOB_START', flush=True); time.sleep(2); print('JOB_DONE')\""
        )
        start = app.exec_tool_registry.call(
            SHELL_TOOL_NAME,
            {"command": command, "mode": "job"},
            _context(session, "sig_detached_job", app),
        )
        assert start.success, start.error
        job_id = str(start.output["job_id"])
        assert {"job_id", "status", "updated_at"} <= start.output.keys()
        assert set(start.output) <= {
            "job_id",
            "status",
            "updated_at",
            "stdout_tail",
            "stdout_truncated",
            "stderr_tail",
            "stderr_truncated",
            "error",
        }
        assert start.output["status"] in {"starting", "running"}
        assert "return_code" not in start.to_agent_dict()
        assert "error" not in start.to_agent_dict()
        assert job_id in app.session_service.get_session(session.session_id).runtime_ids
        assert app.runtime_registry.get(job_id) is not None

        status_context = _context(session, "sig_status_job")
        assert _wait_until(
            lambda: "JOB_START"
            in str(
                app.exec_tool_registry.call(
                    SHELL_JOB_STATUS_NAME,
                    {"job_id": job_id},
                    status_context,
                ).output.get("stdout_tail", "")
            )
        ), "detached job did not persist/serve stdout"
        concise_status = app.exec_tool_registry.call(
            SHELL_JOB_STATUS_NAME,
            {"job_id": job_id},
            status_context,
        )
        assert concise_status.success
        assert {"job_id", "status", "updated_at"} <= concise_status.output.keys()
        assert not {
            "runtime_id",
            "return_code",
            "finished_at",
            "stdout_bytes",
            "stderr_bytes",
            "diagnostic",
        } & concise_status.output.keys()

        # Clean AIIX shutdown detaches the monitor but leaves the supervisor and
        # command running. The durable RuntimeRecord remains nonterminal.
        orchestrator_bus.close_input()
        loop.join(timeout=5.0)
        app.stop()

        (
            recovered_orchestrator,
            recovered_bus,
            recovered_loop,
            recovered_app,
        ) = _build_over(root)
        recovered_session = recovered_app.session_service.get_session(session.session_id)
        report_ids = {
            entry.runtime_id
            for entry in recovered_app.runtime_registry.startup_reconciliation.entries
        }
        assert job_id not in report_ids, "healthy detached job was incorrectly marked lost"
        assert recovered_app.runtime_registry.get(job_id) is not None

        waited = recovered_app.exec_tool_registry.call(
            SHELL_JOB_WAIT_NAME,
            {"job_id": job_id, "wait_seconds": 10},
            _context(recovered_session, "sig_wait_job"),
        )
        assert waited.success, waited.error
        assert waited.output["status"] == "succeeded"
        assert "JOB_DONE" in str(waited.output["stdout_tail"])
        finished_cancel = recovered_app.exec_tool_registry.call(
            SHELL_JOB_CANCEL_NAME,
            {"job_id": job_id},
            _context(recovered_session, "sig_cancel_succeeded_job"),
        )
        assert finished_cancel.success
        assert finished_cancel.output == {
            "job_id": job_id,
            "content": "finished_already",
        }
        stored = recovered_app.storage.runtimes.load(job_id)
        assert _wait_until(
            lambda: (
                (record := recovered_app.storage.runtimes.load(job_id)) is not None
                and record.status == "terminated"
            )
        ), recovered_app.storage.runtimes.load(job_id)
        assert stored is not None

        manifest = recovered_app.shell_execution.load_manifest(job_id)
        notification = manifest.get("notification")
        assert isinstance(notification, dict)
        # What matters here is that recovery created a durable notice at all -- the
        # completion is owed to the requester. Its state is a race under a live
        # orchestrator, which owns the result sink and pays the debt as soon as it
        # sees it; delivery is asserted on its own further down.
        assert notification["state"] in {"pending", "delivered"}, notification

        # Required manifest reads retry a transient decode/sharing window rather
        # than reporting that an existing durable job disappeared.
        manifest_path = app.shell_execution.jobs_root / job_id / "job.json"
        manifest_path.write_text("{", encoding="utf-8")

        def restore_manifest() -> None:
            time.sleep(0.06)
            recovered_app.shell_execution._write_json(  # noqa: SLF001
                manifest_path,
                manifest,
            )

        restorer = threading.Thread(target=restore_manifest)
        restorer.start()
        retried_manifest = recovered_app.shell_execution.load_manifest(job_id)
        restorer.join(timeout=2.0)
        assert retried_manifest["job_id"] == job_id
        # A recovered completion is reported exactly once as the final response to the
        # request that started the job, correlated by that request's signature.
        # Under a live orchestrator the completion has already been delivered: the
        # orchestrator owns the result sink from workspace init and reported it to the
        # requesting agent. That is the shipped path, so assert it happened rather than
        # intercepting ahead of it.
        # Delivery is asynchronous: the job monitor dispatches the completion on its
        # own thread once the supervisor settles, so wait for it rather than assuming
        # it landed before this line.
        assert _wait_until(
            lambda: recovered_app.shell_execution.load_manifest(job_id)["notification"][
                "state"
            ]
            == "delivered"
        ), recovered_app.shell_execution.load_manifest(job_id)["notification"]

        # Re-arm the durable notice to inspect the submission itself. Re-arming is also
        # exactly the crash window this design guards: submission happened, the
        # acknowledgement did not, and a fresh process re-submits.
        submitted: list[object] = []
        manifest = recovered_app.shell_execution.load_manifest(job_id)
        manifest["notification"]["state"] = "pending"
        manifest["notification"]["delivered_at"] = None
        recovered_app.shell_execution._write_json(manifest_path, manifest)  # noqa: SLF001
        recovered_app.shell_execution._queued_notifications.clear()  # noqa: SLF001
        recovered_app.shell_execution.set_result_sink(submitted.append)
        assert len(submitted) == 1, submitted
        assert job_id in submitted[0].content
        assert submitted[0].session_id == recovered_session.session_id
        assert submitted[0].origin == "tool"
        assert submitted[0].signature == manifest["signature"]
        message_id = submitted[0].info_id

        # Retiring the notification durably is what stops a restart from replaying
        # every historical completion: re-scanning now submits nothing.
        recovered_app.shell_execution.dispatch_pending_notifications()
        assert len(submitted) == 1

        # Replay the crash window once more. The deterministic info_id is what keeps
        # the session transcript free of duplicates across the re-submission.
        manifest = recovered_app.shell_execution.load_manifest(job_id)
        manifest["notification"]["state"] = "pending"
        manifest["notification"]["delivered_at"] = None
        recovered_app.shell_execution._write_json(manifest_path, manifest)  # noqa: SLF001
        recovered_app.shell_execution._queued_notifications.clear()  # noqa: SLF001
        recovered_app.shell_execution.dispatch_pending_notifications()
        assert len(submitted) == 2
        assert submitted[1].info_id == message_id

        read = recovered_app.exec_tool_registry.call(
            SHELL_JOB_READ_NAME,
            {"job_id": job_id, "channel": "stdout", "offset": 0, "limit": 8},
            _context(recovered_session, "sig_read_job"),
        )
        assert read.success
        assert read.output["content"] == "JOB_STAR"
        assert read.output["next_offset"] == 8
        read_rest = recovered_app.exec_tool_registry.call(
            SHELL_JOB_READ_NAME,
            {
                "job_id": job_id,
                "channel": "stdout",
                "offset": read.output["next_offset"],
                "limit": 65536,
            },
            _context(recovered_session, "sig_read_job_rest"),
        )
        assert "JOB_START" in (
            str(read.output["content"]) + str(read_rest.output["content"])
        )
        assert "JOB_DONE" in str(read_rest.output["content"])

        cancel_command = (
            f'"{sys.executable}" -c "import time; '
            "print('CANCEL_START', flush=True); time.sleep(30)\""
        )
        second = recovered_app.exec_tool_registry.call(
            SHELL_TOOL_NAME,
            {"command": cancel_command, "mode": "job"},
            _context(recovered_session, "sig_cancel_target", recovered_app),
        )
        assert second.success
        cancel_job_id = str(second.output["job_id"])
        cancelled = recovered_app.exec_tool_registry.call(
            SHELL_JOB_CANCEL_NAME,
            {"job_id": cancel_job_id},
            _context(recovered_session, "sig_cancel_job"),
        )
        assert cancelled.success
        assert cancelled.output == {
            "job_id": cancel_job_id,
            "content": "terminated",
        }
        assert cancelled.to_agent_dict() == {
            "tool_name": SHELL_JOB_CANCEL_NAME,
            "result": "success",
            "output": {
                "job_id": cancel_job_id,
                "content": "terminated",
            },
        }
        cancelled_wait = recovered_app.exec_tool_registry.call(
            SHELL_JOB_WAIT_NAME,
            {"job_id": cancel_job_id, "wait_seconds": 10},
            _context(recovered_session, "sig_wait_cancelled_job"),
        )
        assert cancelled_wait.success
        assert cancelled_wait.output["status"] == "cancelled"
        assert "interrupted" in str(cancelled_wait.output["error"]).lower()
        cancelled_again = recovered_app.exec_tool_registry.call(
            SHELL_JOB_CANCEL_NAME,
            {"job_id": cancel_job_id},
            _context(recovered_session, "sig_cancel_finished_job"),
        )
        assert cancelled_again.success
        assert cancelled_again.output == {
            "job_id": cancel_job_id,
            "content": "terminated_already",
        }

        limited = recovered_app.exec_tool_registry.call(
            SHELL_TOOL_NAME,
            {
                "command": cancel_command,
                "mode": "job",
                "max_runtime_seconds": 0.25,
            },
            _context(recovered_session, "sig_limited_job", recovered_app),
        )
        assert limited.success
        limited_wait = recovered_app.exec_tool_registry.call(
            SHELL_JOB_WAIT_NAME,
            {"job_id": limited.output["job_id"], "wait_seconds": 10},
            _context(recovered_session, "sig_wait_limited_job"),
        )
        assert limited_wait.success
        assert limited_wait.output["status"] == "cancelled", limited_wait.output
        assert "max_runtime_seconds" in str(limited_wait.output["error"])

        # Session scoping prevents another session from probing an opaque ID.
        other = recovered_app.session_service.create_session("other")
        denied = recovered_app.exec_tool_registry.call(
            SHELL_JOB_STATUS_NAME,
            {"job_id": job_id},
            _context(other, "sig_cross_session_job"),
        )
        assert not denied.success
        denied_cancel = recovered_app.exec_tool_registry.call(
            SHELL_JOB_CANCEL_NAME,
            {"job_id": job_id},
            _context(other, "sig_cross_session_cancel"),
        )
        assert not denied_cancel.success
        assert denied_cancel.output["job_id"] == job_id
        assert "does not belong" in str(denied_cancel.output["content"])
        assert denied_cancel.to_agent_dict() == {
            "tool_name": SHELL_JOB_CANCEL_NAME,
            "result": "failed",
            "output": dict(denied_cancel.output),
        }
        assert "does not belong" in str(denied.error)

        recovered_bus.close_input()
        recovered_loop.join(timeout=5.0)
        recovered_app.stop()

    print("durable detached shell job checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
