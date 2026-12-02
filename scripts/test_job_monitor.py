"""Verify the monitor list: unfinished background work found at startup without a scan.

Covers runtime-record entries, the shell-job entry lifecycle, notice delivery only to
sessions a frontend opened, notice expiry, one-time seeding from older spools, and the
startup question (no answer leaves the jobs, deny discards them, approve recovers).
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from aiix.domain.models import RuntimeRecord  # noqa: E402
from aiix.domain.protocol import utc_now_iso  # noqa: E402
from aiix.orchestration.ports import InterfaceEndpoint  # noqa: E402
from aiix.runtime.shell_job_store import process_exists  # noqa: E402
from aiix.runtime.shell_tool import SHELL_JOB_CANCEL_NAME, SHELL_TOOL_NAME  # noqa: E402
from aiix.runtime.tool_registry import ToolExecutionContext  # noqa: E402
from aiix.storage.filesystem import FilesystemStorageProvider  # noqa: E402
from aiix_interface import InterfaceConfig  # noqa: E402
from aiix_interface.secrets import InMemorySecretStore  # noqa: E402
from inproc_harness import InProcApp  # noqa: E402

PYTHON = f'"{sys.executable}"'


def _wait_until(predicate, timeout: float = 15.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return False


def _sleep_command(seconds: float) -> str:
    return f'{PYTHON} -c "import time; time.sleep({seconds})"'


def _context(app: InProcApp, session_id: str, signature: str) -> ToolExecutionContext:
    """The context a main agent's tool call carries, with the shared tool runtime."""

    orchestrator = app.orchestrator
    session = app.context.session_service.get_session(session_id)
    tool_runtime = orchestrator.context.runtime_registry.get(orchestrator.tool_runtime_id)
    return ToolExecutionContext(
        signature=signature,
        session_id=session_id,
        turn_signature=f"turn_{signature}",
        workspace=session.agents[session.main_runtime_id].workspace,
        runtime_id=orchestrator.tool_runtime_id or "",
        source_runtime_id=session.main_runtime_id,
        conduit=tool_runtime.conduit if tool_runtime is not None else None,
        requests=tool_runtime.requests if tool_runtime is not None else None,
    )


def _start(app: InProcApp, session_id: str, signature: str, command: str, mode: str):
    result = app.context.exec_tool_registry.call(
        SHELL_TOOL_NAME,
        {"command": command, "mode": mode},
        _context(app, session_id, signature),
    )
    assert result.success, result.error
    return result


def _entries(app: InProcApp) -> dict[str, dict]:
    return {
        str(entry["signature"]): entry
        for entry in app.context.shell_execution.store.entries()
    }


def _closed_session(app: InProcApp, name: str) -> str:
    """A session with live hosts that no frontend has created or resumed."""

    session = app.context.session_service.create_session(name)
    app.orchestrator._ensure_session_runtimes(session.session_id)  # noqa: SLF001
    return session.session_id


def _new_app(home: str) -> InProcApp:
    os.environ["AIIX_HOME"] = home
    app = InProcApp(InterfaceConfig.load(), secret_store=InMemorySecretStore())
    app.start()
    return app


def _stop(app: InProcApp) -> None:
    app.stop()
    app.context.stop()


def _test_runtime_entries() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        root = Path(temp_dir)
        storage = FilesystemStorageProvider(root)
        repository = storage.runtimes
        now = utc_now_iso()
        record = RuntimeRecord(
            runtime_id="runtime_agent_monitor",
            runtime_kind="agent",
            session_id=None,
            parent_runtime_id=None,
            signature=None,
            status="idle",
            created_at=now,
            updated_at=now,
        )
        repository.save(record)
        entry = storage.layout.monitor_entry_path("runtime", record.runtime_id)
        assert entry.is_file(), "a live runtime record has no monitor entry"
        assert [item.runtime_id for item in repository.list_active()] == [
            record.runtime_id
        ]

        record.status = "lost"
        repository.save(record)
        assert not entry.exists(), "a terminal record kept its monitor entry"
        assert repository.list_active() == []

        # A stale entry (its record never written) is dropped on read.
        stale = storage.layout.monitor_entry_path("runtime", "runtime_agent_gone")
        stale.write_text("{}", encoding="utf-8")
        assert repository.list_active() == []
        assert not stale.exists()

    # Records written before the monitor list existed are listed once, by seeding.
    with tempfile.TemporaryDirectory() as temp_dir:
        root = Path(temp_dir)
        (root / "runtimes").mkdir(parents=True)
        now = utc_now_iso()
        legacy = RuntimeRecord(
            runtime_id="runtime_agent_legacy",
            runtime_kind="agent",
            session_id=None,
            parent_runtime_id=None,
            signature=None,
            status="idle",
            created_at=now,
            updated_at=now,
        )
        (root / "runtimes" / "runtime_agent_legacy.json").write_text(
            json.dumps(legacy.to_dict()), encoding="utf-8"
        )
        storage = FilesystemStorageProvider(root)
        assert [item.runtime_id for item in storage.runtimes.list_active()] == [
            "runtime_agent_legacy"
        ]
        assert storage.layout.monitor_entry_path("runtime", "runtime_agent_legacy").is_file()
    print("runtime records keep monitor entries; list_active reads only those: ok")


def _test_job_entries_and_delivery() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        app = _new_app(temp_dir)
        try:
            manager = app.context.shell_execution
            open_session = app.client.session_id

            # A foreground job leaves no entry once it finished.
            _start(app, open_session, "sig_fg_done", f'{PYTHON} -c "print(1)"', "foreground")
            assert "sig_fg_done" not in _entries(app)

            # A detached job is listed while it runs and leaves once its notice went.
            started = _start(app, open_session, "sig_open_job", _sleep_command(1), "job")
            signature = str(started.output["signature"])
            assert _entries(app)[signature]["state"] == "open"
            assert _wait_until(lambda: signature not in _entries(app)), _entries(app)
            assert manager.load_manifest(signature)["notification"]["state"] == "delivered"

            # In a session no frontend opened, the notice waits with its entry.
            closed = _closed_session(app, "closed")
            started = _start(app, closed, "sig_closed_job", f'{PYTHON} -c "print(2)"', "job")
            held = str(started.output["signature"])
            assert _wait_until(
                lambda: _entries(app).get(held, {}).get("state") == "awaiting_delivery"
            ), _entries(app)
            time.sleep(0.3)
            assert manager.load_manifest(held)["notification"]["state"] == "pending"

            # Opening that session delivers it and takes the job off the list.
            manager.open_session(closed)
            assert held not in _entries(app)
            assert manager.load_manifest(held)["notification"]["state"] == "delivered"
        finally:
            _stop(app)
    print("job entries follow the job; notices wait for an opened session: ok")


def _test_startup_question_discard_expiry_seed_owner() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        home = Path(temp_dir)
        first = _new_app(temp_dir)
        try:
            long_job = str(
                _start(
                    first, first.client.session_id, "sig_long", _sleep_command(60), "job"
                ).output["signature"]
            )
            closed = _closed_session(first, "closed")
            quick = str(
                _start(first, closed, "sig_quick", f'{PYTHON} -c "print(3)"', "job")
                .output["signature"]
            )
            assert _wait_until(
                lambda: _entries(first).get(quick, {}).get("state") == "awaiting_delivery"
            )
            long_dir = first.context.shell_execution.store.job_dir(long_job)
            quick_dir = first.context.shell_execution.store.job_dir(quick)
        finally:
            _stop(first)

        monitor = home / "monitor"
        # Expiry: the waiting notice is older than the 10-day default.
        quick_entry = monitor / f"job.{quick}.json"
        payload = json.loads(quick_entry.read_text(encoding="utf-8"))
        payload["finished_at"] = (
            datetime.now(timezone.utc) - timedelta(days=11)
        ).isoformat()
        quick_entry.write_text(json.dumps(payload), encoding="utf-8")
        # Seeding: the long job predates the list (no entry, no seeded marker).
        (monitor / f"job.{long_job}.json").unlink()
        (monitor / ".seeded.job").unlink()
        # Another live AIIX process owns this entry; startup must leave it alone.
        sleeper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        (monitor / "job.sig_foreign.json").write_text(
            json.dumps(
                {
                    "signature": "sig_foreign",
                    "session_id": "sess_foreign",
                    "detached": True,
                    "state": "open",
                    "owner_pid": sleeper.pid,
                    "finished_at": None,
                }
            ),
            encoding="utf-8",
        )

        second = _new_app(temp_dir)
        try:
            manager = second.context.shell_execution
            entries = _entries(second)
            assert second.client.pending_job_recovery == 1, entries
            assert entries[long_job]["owner_pid"] == 0, entries[long_job]
            assert "sig_foreign" in entries, "another live process's entry was touched"
            assert quick not in entries, "an expired notice kept its entry"
            quick_manifest = json.loads(
                (quick_dir / "manifest.json").read_text(encoding="utf-8")
            )
            assert quick_manifest["notification"]["state"] == "expired"

            supervisor = int(
                json.loads((long_dir / "manifest.json").read_text(encoding="utf-8"))[
                    "supervisor_pid"
                ]
            )
            assert process_exists(supervisor)

            # Leaving without an answer is not a deny: nothing is discarded.
            prompt = second.protocol.job_recovery_prompt()
            assert prompt is not None and prompt.status["code"] == "CONFIRMATION_REQUIRED"
            left = second.protocol.resolve_confirmation(
                prompt.data["interaction"]["id"], False, answered=False
            )
            assert left.status["code"] == "CANCELLED", left.status
            assert second.client.pending_job_recovery == 1
            assert process_exists(supervisor)
            assert manager.pending_recovery_count() == 1

            # An explicit deny discards: processes stop, files go, the entry leaves.
            prompt = second.protocol.job_recovery_prompt()
            denied = second.protocol.resolve_confirmation(
                prompt.data["interaction"]["id"], False
            )
            assert denied.status["code"] == "JOB_RECOVERY_REQUESTED", denied.status
            assert second.wait_for_type(
                InterfaceEndpoint.PortDataType.SHELL_JOBS_RECOVERY
            )
            report = next(
                event
                for event in second.events
                if event.data_type is InterfaceEndpoint.PortDataType.SHELL_JOBS_RECOVERY
            )
            assert report.payload.decision == "discard"
            assert report.payload.discarded == 1, report.payload
            assert _wait_until(lambda: not process_exists(supervisor)), "job kept running"
            assert long_job not in _entries(second)
            assert _wait_until(lambda: not long_dir.exists(), timeout=5.0) or (
                json.loads((long_dir / "manifest.json").read_text(encoding="utf-8"))[
                    "status"
                ]
                == "cancelled"
            )
            assert second.protocol.job_recovery_prompt() is None
        finally:
            _stop(second)
            sleeper.kill()
    print("startup asks; no answer keeps, deny discards; seed, expiry, owner: ok")


def _test_startup_question_recover() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        first = _new_app(temp_dir)
        try:
            session_id = first.client.session_id
            signature = str(
                _start(first, session_id, "sig_keep", _sleep_command(60), "job").output[
                    "signature"
                ]
            )
        finally:
            _stop(first)

        second = _new_app(temp_dir)
        try:
            manager = second.context.shell_execution
            assert second.client.pending_job_recovery == 1
            assert signature not in manager.active_signatures()
            prompt = second.protocol.job_recovery_prompt()
            approved = second.protocol.resolve_confirmation(
                prompt.data["interaction"]["id"], True
            )
            assert approved.status["code"] == "JOB_RECOVERY_REQUESTED", approved.status
            assert second.wait_for_type(
                InterfaceEndpoint.PortDataType.SHELL_JOBS_RECOVERY
            )
            report = next(
                event
                for event in second.events
                if event.data_type is InterfaceEndpoint.PortDataType.SHELL_JOBS_RECOVERY
            )
            assert report.payload.reattached == 1, report.payload
            assert signature in manager.active_signatures()
            entry = _entries(second)[signature]
            assert entry["owner_pid"] == os.getpid() and entry["state"] == "open"
            cancelled = second.context.exec_tool_registry.call(
                SHELL_JOB_CANCEL_NAME,
                {"signature": signature},
                _context(second, session_id, "sig_cancel_keep"),
            )
            assert cancelled.success, cancelled.error
        finally:
            _stop(second)
    print("startup approve reattaches a live job: ok")


def main() -> int:
    _test_runtime_entries()
    _test_job_entries_and_delivery()
    _test_startup_question_discard_expiry_seed_owner()
    _test_startup_question_recover()
    print("job monitor checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
