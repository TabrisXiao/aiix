"""Verify durable detached shell jobs, restart reattachment, logs, and cancel."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from aiix.bootstrap import build_orchestrator  # noqa: E402
from aiix_interface import InterfaceInbox  # noqa: E402
from aiix.orchestration.event_contract import (  # noqa: E402
    Source,
    WorkspaceInit,
    build_workflow_package,
)
from aiix.orchestration.ports import (  # noqa: E402
    InterfaceEndpoint,
    OrchestratorEndpoint,
    PortPackage,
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


def _context(session, signature: str, orchestrator=None) -> ToolExecutionContext:
    """Build the context a tool sees, including the conduit the real caller passes.

    The conduit matters: a detached job is started by creating a job manager entry through
    it and sending the work by id. Omitting it here would silently exercise a
    different path than production takes.

    The tool runtime comes from the orchestrator, not the session: there is one for the
    whole orchestrator (`D7`), shared by every session.
    """

    conduit = None
    requests = None
    tool_runtime_id = None
    if orchestrator is not None:
        tool_runtime_id = orchestrator.tool_runtime_id
        tool_runtime = orchestrator.context.runtime_registry.get(tool_runtime_id)
        conduit = tool_runtime.conduit if tool_runtime is not None else None
        # Both, or the query silently takes the unrouted fallback and the test proves
        # nothing about the path production actually uses.
        requests = tool_runtime.requests if tool_runtime is not None else None
    return ToolExecutionContext(
        signature=signature,
        session_id=session.session_id,
        turn_signature=f"turn_{signature}",
        workspace=session.agents[session.main_runtime_id].workspace,
        runtime_id=tool_runtime_id or "",
        source_runtime_id=session.main_runtime_id,
        conduit=conduit,
        requests=requests,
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
    # Workspace readiness is published to attached frontends, so this stands in as
    # one for as long as it takes to see it.
    inbox = InterfaceInbox()
    orchestrator.attach_interface(inbox.deliver)
    loop = threading.Thread(target=orchestrator.run_forever, daemon=True)
    loop.start()
    bus.submit(
        build_workflow_package(
            OrchestratorEndpoint.PortDataType.WORKSPACE_INIT,
            WorkspaceInit(path=str(root)),
            source=Source.FRONTEND,
        )
    )
    deadline = time.monotonic() + 20.0
    while time.monotonic() < deadline:
        item = inbox.poll(timeout=0.1)
        if (
            isinstance(item, PortPackage)
            and item.data_type is InterfaceEndpoint.PortDataType.WORKSPACE_STATUS
        ):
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
    a job manager entry. It is also opened, as a frontend would, so its job
    completion notices are delivered rather than held.
    """

    session = context.session_service.create_session(name, workspace=str(root))
    orchestrator._ensure_session_runtimes(session.session_id)  # noqa: SLF001
    context.shell_execution.open_session(session.session_id)
    return context.session_service.get_session(session.session_id)


def _kill_supervisor(job_dir: Path) -> None:
    """Terminate a job's supervisor tree so its temp directory can be removed."""

    try:
        manifest = json.loads(
            (job_dir / "manifest.json").read_text(encoding="utf-8")
        )
        pid = int(manifest.get("supervisor_pid") or 0)
    except (OSError, ValueError, TypeError):
        return
    if pid <= 0:
        return
    subprocess.run(
        ["taskkill", "/PID", str(pid), "/T", "/F"],
        capture_output=True,
        check=False,
    )
    # The supervisor releases its handles asynchronously; give Windows a moment
    # before the caller tries to unlink the files it had open.
    time.sleep(0.5)


def _test_job_finished_while_down_is_delivered_not_lost() -> int:
    """A job that finished while aiix was down still owes its close report.

    Startup recovery has **three** outcomes, not two, and this is the middle one:
    revived / *deliver-then-drop* / lost. A job whose supervisor exited while nothing
    was listening is not alive, so it cannot be revived — but it is not lost either.
    It ran, it produced a result, and the agent waiting on it is owed that result.

    Marking it `lost` would be a lie in the direction that costs most: the requester is
    told nothing can be known about work that in fact succeeded.

    The crash is simulated by writing `result.json` the way a supervisor does and then
    rebuilding, rather than by racing a real process to finish inside the window where
    aiix happens to be down. The branch under test is the same one either way, and the
    race would only make the test flaky.
    """

    with tempfile.TemporaryDirectory() as temp_dir:
        root = Path(temp_dir)
        orchestrator, bus, loop, app = _build_over(root)
        session = _session_with_runtimes(orchestrator, app, "finished while down", root)

        started = app.exec_tool_registry.call(
            SHELL_TOOL_NAME,
            {
                "command": f'"{sys.executable}" -c "import time; time.sleep(30)"',
                "mode": "job",
            },
            _context(session, "sig_finished_while_down", orchestrator),
        )
        assert started.success, started.error
        signature = str(started.output["signature"])

        bus.close_input()
        loop.join(timeout=5.0)
        app.stop()

        # What the supervisor writes when the command ends. aiix is down, so nobody
        # reads it until the next startup.
        job_dir = root / "sessions" / session.session_id / "temp" / signature
        finished_at = "2026-01-01T00:00:00+00:00"
        (job_dir / "result.json").write_text(
            json.dumps(
                {
                    "signature": signature,
                    "status": "succeeded",
                    "return_code": 0,
                    "error": None,
                    "finished_at": finished_at,
                }
            ),
            encoding="utf-8",
        )

        recovered_orchestrator, recovered_bus, recovered_loop, recovered_app = (
            _build_over(root)
        )
        try:
            _ = recovered_orchestrator
            # Not lost, and not revived either: nothing is running to reattach to.
            report = recovered_app.runtime_registry.startup_reconciliation
            lost_ids = {entry.runtime_id for entry in report.entries}
            assert signature not in lost_ids, (
                "a job that finished while aiix was down was reported lost"
            )
            assert recovered_app.runtime_registry.get(signature) is None, (
                "a finished job must not be revived as a live runtime"
            )

            # Jobs never create runtime records; the manifest is the authority.
            assert recovered_app.storage.runtimes.load(signature) is None

            # Startup only finds it in the monitor list; the user decides.
            assert recovered_app.shell_execution.pending_recovery_count() == 1
            counts = recovered_app.shell_execution.recover_pending()
            assert counts == {"reattached": 0, "finished": 1, "lost": 0}, counts

            # And the obligation to report is written down, so the agent is told.
            manifest = json.loads(
                (job_dir / "manifest.json").read_text(encoding="utf-8")
            )
            assert manifest["status"] == "succeeded", manifest["status"]
            notification = manifest.get("notification")
            assert isinstance(notification, dict), manifest
            assert notification["state"] in {"pending", "delivered"}, notification
            assert notification["target_runtime_id"] == session.main_runtime_id, (
                notification
            )
        finally:
            recovered_bus.close_input()
            recovered_loop.join(timeout=5.0)
            recovered_app.stop()
            # The supervisor is genuinely still running -- the point of the test is
            # that aiix believes it finished. Nothing will reap it, and on Windows it
            # holds its log files open, so the temp directory cannot be removed while
            # it lives.
            _kill_supervisor(job_dir)

    print("a job that finished while down is delivered, not lost: ok")
    return 0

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
            _context(session, "sig_foreground_job", orchestrator),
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
                _context(session, "sig_multiline_foreground_job", orchestrator),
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
                _context(session, "sig_stdin_disabled_error", orchestrator),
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
            _context(session, "sig_detached_job", orchestrator),
        )
        assert start.success, start.error
        signature = str(start.output["signature"])
        assert {"signature", "status", "updated_at"} <= start.output.keys()
        assert set(start.output) <= {
            "signature",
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
        assert signature not in app.session_service.get_session(session.session_id).runtime_ids
        assert app.runtime_registry.get(signature) is None
        assert signature in app.shell_execution.active_signatures()
        identity_manifest = app.shell_execution.load_manifest(signature)
        assert identity_manifest["signature"] == signature
        assert "job_id" not in identity_manifest
        assert "runtime_id" not in identity_manifest

        peer = app.exec_tool_registry.call(
            SHELL_TOOL_NAME,
            {
                "command": f'"{sys.executable}" -c "import time; time.sleep(30)"',
                "mode": "job",
            },
            _context(session, "sig_detached_peer", orchestrator),
        )
        assert peer.success, peer.error
        peer_signature = str(peer.output["signature"])
        assert {signature, peer_signature} <= set(
            app.shell_execution.active_signatures()
        )
        peer_cancel = app.exec_tool_registry.call(
            SHELL_JOB_CANCEL_NAME,
            {"signature": peer_signature},
            _context(session, "sig_cancel_peer", orchestrator),
        )
        assert peer_cancel.success, peer_cancel.error
        primary_after_peer_cancel = app.shell_execution.status(
            signature,
            session_id=session.session_id,
        )
        assert primary_after_peer_cancel["status"] != "cancelled"

        status_context = _context(session, "sig_status_job", orchestrator)
        assert _wait_until(
            lambda: "JOB_START"
            in str(
                app.exec_tool_registry.call(
                    SHELL_JOB_STATUS_NAME,
                    {"signature": signature},
                    status_context,
                ).output.get("stdout_tail", "")
            )
        ), "detached job did not persist/serve stdout"
        concise_status = app.exec_tool_registry.call(
            SHELL_JOB_STATUS_NAME,
            {"signature": signature},
            status_context,
        )
        assert concise_status.success
        assert {"signature", "status", "updated_at"} <= concise_status.output.keys()
        assert not {
            "runtime_id",
            "return_code",
            "finished_at",
            "stdout_bytes",
            "stderr_bytes",
            "diagnostic",
        } & concise_status.output.keys()

        # Clean AIIX shutdown detaches the manager while leaving the supervisor and
        # command running. No per-job RuntimeRecord exists.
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
        assert signature not in report_ids, "healthy detached job was incorrectly marked lost"
        assert recovered_app.runtime_registry.get(signature) is None
        # Startup lists it for the user's decision and does not reattach on its own.
        assert signature not in recovered_app.shell_execution.active_signatures()
        assert recovered_app.shell_execution.pending_recovery_count() == 1
        counts = recovered_app.shell_execution.recover_pending()
        assert counts == {"reattached": 1, "finished": 0, "lost": 0}, counts
        assert signature in recovered_app.shell_execution.active_signatures()
        # The session is opened as a frontend would, so its notices are delivered.
        recovered_app.shell_execution.open_session(session.session_id)

        waited = recovered_app.exec_tool_registry.call(
            SHELL_JOB_WAIT_NAME,
            {"signature": signature, "wait_seconds": 10},
            _context(recovered_session, "sig_wait_job", recovered_orchestrator),
        )
        assert waited.success, waited.error
        assert waited.output["status"] == "succeeded"
        assert "JOB_DONE" in str(waited.output["stdout_tail"])

        # A live job query runs in the same shared runtime and manager as its shell
        # execution tool; it does not address a per-job port.
        live = recovered_app.exec_tool_registry.call(
            SHELL_TOOL_NAME,
            {
                "command": f'"{sys.executable}" -c "import time; time.sleep(20)"',
                "mode": "job",
            },
            _context(recovered_session, "sig_routed_probe", recovered_orchestrator),
        )
        assert live.success, live.error
        live_signature = str(live.output["signature"])
        routed = recovered_app.exec_tool_registry.call(
            SHELL_JOB_STATUS_NAME,
            {"signature": live_signature},
            _context(recovered_session, "sig_routed_status", recovered_orchestrator),
        )
        assert routed.success, routed.error
        assert routed.output["signature"] == live_signature
        assert recovered_app.runtime_registry.get(live_signature) is None
        recovered_app.exec_tool_registry.call(
            SHELL_JOB_CANCEL_NAME,
            {"signature": live_signature},
            _context(recovered_session, "sig_routed_cleanup", recovered_orchestrator),
        )
        print("a live job is queried through the shared manager: ok")
        finished_cancel = recovered_app.exec_tool_registry.call(
            SHELL_JOB_CANCEL_NAME,
            {"signature": signature},
            _context(recovered_session, "sig_cancel_succeeded_job", recovered_orchestrator),
        )
        assert finished_cancel.success
        assert finished_cancel.output == {
            "signature": signature,
            "content": "finished_already",
        }
        assert recovered_app.storage.runtimes.load(signature) is None

        manifest = recovered_app.shell_execution.load_manifest(signature)
        notification = manifest.get("notification")
        assert isinstance(notification, dict)
        # What matters here is that recovery created a durable notice at all -- the
        # completion is owed to the requester. Its state is a race under a live
        # orchestrator, which owns the result sink and pays the debt as soon as it
        # sees it; delivery is asserted on its own further down.
        assert notification["state"] in {"pending", "delivered"}, notification

        # Required manifest reads retry a transient decode/sharing window rather
        # than reporting that an existing durable job disappeared.
        manifest_path = (
            recovered_app.shell_execution.store.job_dir(signature)
            / "manifest.json"
        )
        manifest_path.write_text("{", encoding="utf-8")

        def restore_manifest() -> None:
            time.sleep(0.06)
            recovered_app.shell_execution._write_json(  # noqa: SLF001
                manifest_path,
                manifest,
            )

        restorer = threading.Thread(target=restore_manifest)
        restorer.start()
        retried_manifest = recovered_app.shell_execution.load_manifest(signature)
        restorer.join(timeout=2.0)
        assert retried_manifest["signature"] == signature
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
            lambda: recovered_app.shell_execution.load_manifest(signature)["notification"][
                "state"
            ]
            == "delivered"
        ), recovered_app.shell_execution.load_manifest(signature)["notification"]

        # Re-arm the durable notice to inspect the submission itself. Re-arming is also
        # exactly the crash window this design guards: submission happened, the
        # acknowledgement did not, and a fresh process re-submits.
        submitted: list[object] = []
        manifest = recovered_app.shell_execution.load_manifest(signature)
        manifest["notification"]["state"] = "pending"
        manifest["notification"]["delivered_at"] = None
        recovered_app.shell_execution._write_json(manifest_path, manifest)  # noqa: SLF001
        # The entry still says a notice is owed, as it does in that crash window.
        recovered_app.shell_execution.store.settle_entry(manifest)
        recovered_app.shell_execution._queued_notifications.clear()  # noqa: SLF001
        recovered_app.shell_execution.set_result_sink(submitted.append)
        # Installing a sink delivers nothing; opening the session does.
        assert submitted == []
        recovered_app.shell_execution.open_session(recovered_session.session_id)
        assert len(submitted) == 1, submitted
        assert signature in submitted[0].content
        assert submitted[0].session_id == recovered_session.session_id
        assert submitted[0].origin == "tool"
        assert submitted[0].signature == manifest["signature"]
        message_id = submitted[0].info_id

        # Retiring the notification durably is what stops a restart from replaying
        # every historical completion: opening again submits nothing.
        recovered_app.shell_execution.open_session(recovered_session.session_id)
        assert len(submitted) == 1

        # Replay the crash window once more. The deterministic info_id is what keeps
        # the session transcript free of duplicates across the re-submission.
        manifest = recovered_app.shell_execution.load_manifest(signature)
        manifest["notification"]["state"] = "pending"
        manifest["notification"]["delivered_at"] = None
        recovered_app.shell_execution._write_json(manifest_path, manifest)  # noqa: SLF001
        recovered_app.shell_execution.store.settle_entry(manifest)
        recovered_app.shell_execution._queued_notifications.clear()  # noqa: SLF001
        recovered_app.shell_execution.open_session(recovered_session.session_id)
        assert len(submitted) == 2
        assert submitted[1].info_id == message_id

        read = recovered_app.exec_tool_registry.call(
            SHELL_JOB_READ_NAME,
            {"signature": signature, "channel": "stdout", "offset": 0, "limit": 8},
            _context(recovered_session, "sig_read_job", recovered_orchestrator),
        )
        assert read.success
        assert read.output["content"] == "JOB_STAR"
        assert read.output["next_offset"] == 8
        read_rest = recovered_app.exec_tool_registry.call(
            SHELL_JOB_READ_NAME,
            {
                "signature": signature,
                "channel": "stdout",
                "offset": read.output["next_offset"],
                "limit": 65536,
            },
            _context(recovered_session, "sig_read_job_rest", recovered_orchestrator),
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
            _context(recovered_session, "sig_cancel_target", recovered_orchestrator),
        )
        assert second.success
        cancel_signature = str(second.output["signature"])
        cancelled = recovered_app.exec_tool_registry.call(
            SHELL_JOB_CANCEL_NAME,
            {"signature": cancel_signature},
            _context(recovered_session, "sig_cancel_job", recovered_orchestrator),
        )
        assert cancelled.success
        assert cancelled.output == {
            "signature": cancel_signature,
            "content": "terminated",
        }
        assert cancelled.to_agent_dict() == {
            "tool_name": SHELL_JOB_CANCEL_NAME,
            "result": "success",
            "output": {
                "signature": cancel_signature,
                "content": "terminated",
            },
        }
        cancelled_wait = recovered_app.exec_tool_registry.call(
            SHELL_JOB_WAIT_NAME,
            {"signature": cancel_signature, "wait_seconds": 10},
            _context(recovered_session, "sig_wait_cancelled_job", recovered_orchestrator),
        )
        assert cancelled_wait.success
        assert cancelled_wait.output["status"] == "cancelled"
        assert "interrupted" in str(cancelled_wait.output["error"]).lower()
        cancelled_again = recovered_app.exec_tool_registry.call(
            SHELL_JOB_CANCEL_NAME,
            {"signature": cancel_signature},
            _context(recovered_session, "sig_cancel_finished_job", recovered_orchestrator),
        )
        assert cancelled_again.success
        assert cancelled_again.output == {
            "signature": cancel_signature,
            "content": "terminated_already",
        }

        limited = recovered_app.exec_tool_registry.call(
            SHELL_TOOL_NAME,
            {
                "command": cancel_command,
                "mode": "job",
                "max_runtime_seconds": 0.25,
            },
            _context(recovered_session, "sig_limited_job", recovered_orchestrator),
        )
        assert limited.success
        limited_wait = recovered_app.exec_tool_registry.call(
            SHELL_JOB_WAIT_NAME,
            {"signature": limited.output["signature"], "wait_seconds": 10},
            _context(recovered_session, "sig_wait_limited_job", recovered_orchestrator),
        )
        assert limited_wait.success
        assert limited_wait.output["status"] == "cancelled", limited_wait.output
        assert "max_runtime_seconds" in str(limited_wait.output["error"])

        # Session scoping prevents another session from probing an opaque ID.
        other = recovered_app.session_service.create_session("other")
        denied = recovered_app.exec_tool_registry.call(
            SHELL_JOB_STATUS_NAME,
            {"signature": signature},
            _context(other, "sig_cross_session_job"),
        )
        assert not denied.success
        denied_cancel = recovered_app.exec_tool_registry.call(
            SHELL_JOB_CANCEL_NAME,
            {"signature": signature},
            _context(other, "sig_cross_session_cancel"),
        )
        assert not denied_cancel.success
        assert denied_cancel.output["signature"] == signature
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

    _test_job_finished_while_down_is_delivered_not_lost()

    print("durable detached shell job checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
