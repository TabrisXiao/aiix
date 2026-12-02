"""Shared shell-job manager owned by the process-wide shell execution runtime."""

from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable

from aiix.domain.protocol import utc_now_iso
from aiix.runtime.agent_update import AgentUpdateType
from aiix.runtime.runtime_completion import BackgroundResult, BackgroundResultSink
from aiix.runtime.runtime_modules import AgentRuntimeModule
from aiix.runtime.runtime_request import RequestResponse, RequestStage
from aiix.runtime.runtime_scheduler import RuntimeLease
from aiix.runtime.shell_job_store import (
    SHELL_JOB_SCHEMA_VERSION,
    SHELL_JOB_TERMINAL_STATUSES,
    ShellJobError,
    ShellJobStore,
    process_exists,
)
from aiix.runtime.tool_registry import ToolExecutionContext, ToolResult

if TYPE_CHECKING:
    from aiix.runtime.runtime_registry import RuntimeRegistry

_WINDOWS_TIMEOUT_STDIN_ERROR = (
    "input redirection is not supported, exiting the process immediately."
)
_WINDOWS_TIMEOUT_COMMAND = re.compile(
    r"(?<![A-Za-z0-9_.])timeout(?:\.exe)?(?=\s|$)", re.IGNORECASE
)
_WINDOWS_TIMEOUT_DIAGNOSTIC = (
    "AIIX runs shell commands with noninteractive standard input. Windows "
    "timeout.exe requires console input, so its 'Input redirection is not "
    "supported' message refers to disabled stdin; it is not caused by stdout "
    "redirection such as '> nul'. Use PowerShell Start-Sleep for delays."
)


class ShellJobManager:
    """Manage every signature-keyed shell job for one ``ShellExecutionRuntime``.

    Supervisors remain one OS process per command so detached work can outlive AIIX.
    In-process monitoring is consolidated into this manager's single loop; a job is
    durable managed work, never a ``RuntimeObject``.
    """

    def __init__(
        self,
        artifact_root_for_session: Callable[[str | None], Path],
        iter_artifact_roots: Callable[[], Any],
        runtime_registry: "RuntimeRegistry",
        *,
        monitor_dir: Path,
        notice_expiry_days: float = 10.0,
        monitor_interval_seconds: float = 0.1,
        heartbeat_interval_seconds: float = 1.0,
        stale_after_seconds: float = 10.0,
        result_tail_bytes: int = 32768,
        default_max_runtime_seconds: float | None = None,
        cancel_grace_seconds: float = 5.0,
    ) -> None:
        self.store = ShellJobStore(
            artifact_root_for_session,
            iter_artifact_roots,
            monitor_dir=monitor_dir,
            heartbeat_interval_seconds=heartbeat_interval_seconds,
            stale_after_seconds=stale_after_seconds,
            result_tail_bytes=result_tail_bytes,
        )
        self.runtime_registry = runtime_registry
        self.monitor_interval_seconds = max(0.05, monitor_interval_seconds)
        self.default_max_runtime_seconds = default_max_runtime_seconds
        self.cancel_grace_seconds = max(0.25, cancel_grace_seconds)
        self._condition = threading.Condition(threading.RLock())
        self._managed: set[str] = set()
        self._leases: dict[str, RuntimeLease] = {}
        self._stop = threading.Event()
        self._monitor: threading.Thread | None = None
        self._conduit: Any = None
        self._result_sink: BackgroundResultSink | None = None
        self._queued_notifications: set[str] = set()
        self._reported_starts: set[str] = set()
        self.notice_expiry_days = max(0.0, notice_expiry_days)
        # Sessions a frontend created or resumed in this process. Only these receive
        # completion notices at once; any other session's notice waits, so a session
        # nobody is looking at never runs an unrequested turn.
        self._open_sessions: set[str] = set()
        # Entries an earlier process left open, found at startup, until the user
        # decides to recover or discard them.
        self._pending_recovery: dict[str, dict[str, Any]] = {}

    @property
    def heartbeat_interval_seconds(self) -> float:
        return self.store.heartbeat_interval_seconds

    @property
    def stale_after_seconds(self) -> float:
        return self.store.stale_after_seconds

    @property
    def result_tail_bytes(self) -> int:
        return self.store.result_tail_bytes

    def start(self, conduit: Any) -> None:
        """Start the single monitor loop after its owning runtime is admitted."""

        with self._condition:
            self._conduit = conduit
            if self._monitor is not None and self._monitor.is_alive():
                return
            self._stop.clear()
            self._monitor = threading.Thread(
                target=self._monitor_loop,
                name="aiix-shell-job-manager",
                daemon=True,
            )
            self._monitor.start()

    def stop(self, reason: str = "shell execution runtime stopped") -> None:
        """Stop monitoring without cancelling detached supervisor processes."""

        _ = reason
        self._stop.set()
        with self._condition:
            self._condition.notify_all()
            monitor = self._monitor
        if monitor is not None and monitor is not threading.current_thread():
            monitor.join(timeout=5.0)
        with self._condition:
            signatures = tuple(self._managed)
            self._monitor = None
            self._conduit = None
        for signature in signatures:
            self._release_tracking(signature)

    def active_signatures(self) -> tuple[str, ...]:
        with self._condition:
            return tuple(sorted(self._managed))

    def load_manifest(self, signature: str) -> dict[str, Any]:
        return self.store.load_manifest(signature)

    def _read_manifest_path(self, path: Path) -> dict[str, Any]:
        return self.store.read_manifest_path(path)

    def _job_dir(self, signature: str, session_id: str | None = None) -> Path:
        return self.store.job_dir(signature, session_id)

    def _require_session_job(
        self, signature: str, session_id: str
    ) -> dict[str, Any]:
        return self.store.require_session_job(signature, session_id)

    @staticmethod
    def _read_json_optional(path: Path) -> dict[str, Any] | None:
        return ShellJobStore.read_json_optional(path)

    @staticmethod
    def _write_json(path: Path, payload: dict[str, Any]) -> None:
        ShellJobStore.write_json(path, payload)

    def set_result_sink(self, sink: BackgroundResultSink) -> None:
        self._result_sink = sink

    # -- Monitor list: startup, recovery, delivery ------------------------------

    def prepare_startup(self) -> int:
        """Read the monitor list once; return how many jobs need the user's decision.

        Only the entries are read. Pending notices older than the expiry are dropped.
        An `open` entry whose owner process is gone is unfinished work of an earlier
        AIIX run; it waits for `recover_pending` or `discard_pending`. An entry whose
        owner is another live AIIX process belongs to that process and is left alone.
        """

        self.store.seed_entries_once()
        self._expire_notices()
        pending = {
            str(entry["signature"]): entry
            for entry in self.store.entries()
            if entry.get("state") == "open" and not _owner_alive(entry)
        }
        with self._condition:
            self._pending_recovery = pending
        return len(pending)

    def pending_recovery_count(self) -> int:
        with self._condition:
            return len(self._pending_recovery)

    def recover_pending(self) -> dict[str, int]:
        """Recover every job found at startup; return how many ended each way.

        - its supervisor still runs and beats: reattached, completion arrives as usual;
        - its supervisor wrote a final result: settled as finished while away;
        - otherwise nobody can say how it ended: marked `lost`.

        A settled detached job's notice goes to its agent now when its session is
        open, and otherwise when that session is next opened.
        """

        counts = {"reattached": 0, "finished": 0, "lost": 0}
        for entry in self._take_pending():
            try:
                outcome = self._recover_job(entry)
            except Exception:  # noqa: BLE001
                # Its entry stays; the next start asks again.
                continue
            if outcome in counts:
                counts[outcome] += 1
        return counts

    def discard_pending(self) -> dict[str, int]:
        """Stop and delete every job found at startup, as the user asked.

        Live processes are terminated, the manifest is closed as `cancelled` with
        its notice withdrawn, the entry leaves the list, and the spool is deleted.
        A spool Windows still holds open is left for retention, which may now
        delete it.
        """

        discarded = 0
        for entry in self._take_pending():
            try:
                self._discard_job(entry)
            except Exception:  # noqa: BLE001
                continue
            discarded += 1
        return {"discarded": discarded}

    def open_session(self, session_id: str) -> None:
        """Mark a session as open in this process and deliver its waiting notices."""

        if not session_id:
            return
        with self._condition:
            self._open_sessions.add(session_id)
        for entry in self.store.entries():
            if (
                entry.get("session_id") != session_id
                or entry.get("state") != "awaiting_delivery"
                or _owner_alive(entry)
            ):
                continue
            try:
                self._dispatch_completion(self._entry_manifest(entry))
            except Exception:  # noqa: BLE001
                continue

    def _take_pending(self) -> list[dict[str, Any]]:
        with self._condition:
            pending = list(self._pending_recovery.values())
            self._pending_recovery = {}
        return pending

    def _entry_manifest(self, entry: dict[str, Any]) -> dict[str, Any]:
        signature = str(entry["signature"])
        session_id = str(entry.get("session_id") or "")
        return self.store.read_manifest_path(
            self._job_dir(signature, session_id or None) / "manifest.json"
        )

    def _recover_job(self, entry: dict[str, Any]) -> str:
        signature = str(entry["signature"])
        try:
            manifest = self._entry_manifest(entry)
        except ShellJobError:
            # The spool is gone: there is nothing left to recover or report.
            self.store.remove_entry(signature)
            return "missing"
        session_id = str(manifest["session_id"])
        outcome = "settled"
        if str(manifest["status"]) not in SHELL_JOB_TERMINAL_STATUSES:
            result = self._read_json_optional(self._job_dir(signature) / "result.json")
            if result is not None and str(result.get("status")) in (
                SHELL_JOB_TERMINAL_STATUSES
            ):
                manifest.update(
                    {
                        "status": str(result["status"]),
                        "return_code": result.get("return_code"),
                        "error": result.get("error"),
                        "finished_at": result.get("finished_at"),
                        "updated_at": result.get("finished_at") or utc_now_iso(),
                    }
                )
                self.store.persist_completion_notification(manifest)
                self.store.write_manifest(manifest)
                outcome = "finished"
            elif self.store.supervisor_is_healthy(manifest):
                if not self._admit_existing(signature, session_id):
                    raise ShellJobError(f"Shell job could not be reattached: {signature}")
                # This process now owns it.
                self.store.settle_entry(manifest)
                return "reattached"
            else:
                self.store.mark_lost(manifest, "Shell supervisor stopped unexpectedly.")
                outcome = "lost"
        else:
            # Finished, but the previous process stopped before settling its entry.
            self.store.persist_completion_notification(manifest)
            self.store.write_manifest(manifest)
        self._dispatch_completion(manifest)
        return outcome

    def _discard_job(self, entry: dict[str, Any]) -> None:
        signature = str(entry["signature"])
        try:
            manifest = self._entry_manifest(entry)
        except ShellJobError:
            self.store.remove_entry(signature)
            return
        job_dir = self._job_dir(signature)
        if str(manifest["status"]) not in SHELL_JOB_TERMINAL_STATUSES:
            for pid_key in ("command_pid", "supervisor_pid"):
                pid = _positive_int(manifest.get(pid_key))
                if pid is not None and process_exists(pid):
                    _terminate_pid_tree(pid)
            timestamp = utc_now_iso()
            manifest.update(
                {
                    "status": "cancelled",
                    "error": "Discarded by the user when AIIX started.",
                    "finished_at": timestamp,
                    "updated_at": timestamp,
                }
            )
        notification = manifest.get("notification")
        if isinstance(notification, dict) and notification.get("state") == "pending":
            notification["state"] = "discarded"
        # Closing the manifest also takes the job off the monitor list.
        self.store.write_manifest(manifest)
        errors: list[str] = []
        self.runtime_registry.artifact_guard.delete_if_inactive(
            job_dir, job_dir.parent, errors
        )

    def _expire_notices(self) -> None:
        """Withdraw pending notices older than the expiry, so their spools can go."""

        cutoff = datetime.now(timezone.utc).timestamp() - (
            self.notice_expiry_days * 86400.0
        )
        for entry in self.store.entries():
            if entry.get("state") != "awaiting_delivery" or _owner_alive(entry):
                continue
            finished = _parse_timestamp(entry.get("finished_at"))
            if finished is None or finished.timestamp() >= cutoff:
                continue
            try:
                manifest = self._entry_manifest(entry)
            except ShellJobError:
                self.store.remove_entry(str(entry["signature"]))
                continue
            notification = manifest.get("notification")
            if isinstance(notification, dict) and notification.get("state") == "pending":
                notification["state"] = "expired"
                notification["expired_at"] = utc_now_iso()
            self.store.write_manifest(manifest)

    def _admit_existing(self, signature: str, session_id: str) -> bool:
        admission, lease = self.runtime_registry.scheduler.acquire_shell_job(
            signature, session_id, recovered=True
        )
        if not admission or lease is None:
            return False
        path = self._job_dir(signature, session_id)
        self.runtime_registry.artifact_guard.activate(path)
        with self._condition:
            self._managed.add(signature)
            self._leases[signature] = lease
            # This job was acknowledged before the previous process stopped. It
            # needs only its eventual completion projection in this process.
            self._reported_starts.add(signature)
            self._condition.notify_all()
        return True

    def _admit_new(self, signature: str, session_id: str) -> None:
        admission, lease = self.runtime_registry.scheduler.acquire_shell_job(
            signature, session_id
        )
        if not admission or lease is None:
            raise ShellJobError(admission.message)
        path = self._job_dir(signature, session_id)
        self.runtime_registry.artifact_guard.activate(path)
        with self._condition:
            self._managed.add(signature)
            self._leases[signature] = lease
            self._condition.notify_all()

    def _release_tracking(self, signature: str) -> None:
        with self._condition:
            self._managed.discard(signature)
            lease = self._leases.pop(signature, None)
            self._reported_starts.discard(signature)
            self._condition.notify_all()
        if lease is not None:
            lease.release()
        self.runtime_registry.artifact_guard.deactivate(self._job_dir(signature))
        # A foreground job ends without this process writing its manifest, and a
        # stopping process leaves unfinished jobs listed for the next start.
        try:
            self.store.settle_entry(self.load_manifest(signature))
        except ShellJobError:
            self.store.remove_entry(signature)

    def _monitor_loop(self) -> None:
        while not self._stop.is_set():
            with self._condition:
                signatures = tuple(self._managed)
            for signature in signatures:
                if self._stop.is_set():
                    break
                try:
                    manifest = self.reconcile_live_health(
                        self.load_manifest(signature)
                    )
                except Exception:  # noqa: BLE001
                    continue
                with self._condition:
                    self._condition.notify_all()
                if str(manifest["status"]) not in SHELL_JOB_TERMINAL_STATUSES:
                    continue
                self.store.persist_completion_notification(manifest)
                self.store.write_manifest(manifest)
                with self._condition:
                    start_was_reported = signature in self._reported_starts
                if bool(manifest.get("detached")) and not start_was_reported:
                    # A very short job can finish before its launching operation
                    # returns. Hold completion until the frontend's started package
                    # has been enqueued so the visible lifecycle stays ordered.
                    continue
                self._dispatch_completion(manifest)
                self._release_tracking(signature)
            self._stop.wait(self.monitor_interval_seconds)

    def execute_shell(
        self, payload: dict[str, object], context: ToolExecutionContext
    ) -> ToolResult:
        """Launch one signature-keyed foreground or detached command."""

        command = payload.get("command")
        if not isinstance(command, str) or not command.strip():
            return ToolResult(
                tool_name="shell_command",
                success=False,
                error="Missing required string field 'command'.",
            )
        mode = str(payload.get("mode", "foreground")).strip().lower()
        if mode not in {"foreground", "job"}:
            return ToolResult(
                tool_name="shell_command",
                success=False,
                error="Field 'mode' must be 'foreground' or 'job'.",
            )
        signature = str(context.signature or "")
        session_id = str(context.session_id or "")
        source_runtime_id = str(context.source_runtime_id or "")
        if not signature or not session_id or not source_runtime_id:
            return ToolResult(
                tool_name="shell_command",
                success=False,
                error="Shell execution requires signature/session/runtime correlation.",
            )
        if mode == "job" and context.conduit is None:
            return ToolResult(
                tool_name="shell_command",
                success=False,
                error="A detached shell job requires the shared runtime conduit.",
            )
        cwd_value = payload.get("working_directory")
        cwd = (
            Path(cwd_value)
            if isinstance(cwd_value, str) and cwd_value.strip()
            else Path(context.workspace)
            if context.workspace
            else Path.cwd()
        ).resolve()
        if not cwd.is_dir():
            return ToolResult(
                tool_name="shell_command",
                success=False,
                error=f"Working directory does not exist: {cwd}",
            )
        raw_limit = payload.get(
            "max_runtime_seconds", self.default_max_runtime_seconds
        )
        try:
            max_runtime_seconds = None if raw_limit is None else float(raw_limit)
        except (TypeError, ValueError):
            return ToolResult(
                tool_name="shell_command",
                success=False,
                error="max_runtime_seconds must be a positive number or null.",
            )
        if max_runtime_seconds is not None and max_runtime_seconds <= 0:
            return ToolResult(
                tool_name="shell_command",
                success=False,
                error="max_runtime_seconds must be greater than zero.",
            )

        try:
            manifest, created = self._prepare_job(
                signature=signature,
                session_id=session_id,
                source_runtime_id=source_runtime_id,
                notification_target_runtime_id=source_runtime_id,
                command=command,
                cwd=cwd,
                detached=mode == "job",
                turn_signature=context.turn_signature,
                max_runtime_seconds=max_runtime_seconds,
            )
            if created:
                self.launch_supervisor(signature)
            manifest = self._wait_until_started(signature, timeout=10.0)
        except Exception as exc:  # noqa: BLE001
            try:
                self.fail_start(signature, str(exc))
            except Exception:  # noqa: BLE001
                pass
            try:
                self._release_tracking(signature)
            except Exception:  # noqa: BLE001
                pass
            return ToolResult(tool_name="shell_command", success=False, error=str(exc))

        if mode == "job":
            source_runtime = self.runtime_registry.get(source_runtime_id)
            source_is_subagent = (
                source_runtime is not None
                and source_runtime.check_status().runtime_kind == "subagent"
            )
            notify_started = getattr(context.event_sink, "on_shell_job_started", None)
            if callable(notify_started):
                notify_started(session_id, signature)
            self.report_job_started(signature, context.conduit)
            return ToolResult(
                tool_name="shell_command",
                success=True,
                output=_agent_job_status(self.status(signature, session_id=session_id)),
                # A session agent returns control to the frontend while detached work
                # continues. A subagent stays alive and decides whether to wait,
                # finish other work, or explicitly call yield_control.
                yield_after_append=not source_is_subagent,
            )
        return self._wait_foreground(signature, context)

    def prepare_subagent_handoff(
        self,
        *,
        source_runtime_id: str,
        session_id: str,
        signatures: tuple[str, ...],
        summary: str,
    ) -> dict[str, object]:
        """Validate a subagent yield and return its post-commit handoff action.

        Validation happens while the tool call is executing. The returned callback
        writes the durable routing override only after the successful tool result is
        appended to the subagent transcript, so recovery can always explain why a
        completion changed owners.
        """

        if not source_runtime_id or not session_id:
            raise ShellJobError("Yield requires subagent runtime/session correlation.")
        runtime = self.runtime_registry.get(source_runtime_id)
        if runtime is None or runtime.check_status().runtime_kind != "subagent":
            raise ShellJobError("The current execution does not support yielding control.")
        parent_runtime_id = str(runtime.record.parent_runtime_id or "")
        if not parent_runtime_id:
            raise ShellJobError("Subagent has no parent runtime to yield to.")
        parent = self.runtime_registry.get(parent_runtime_id)
        if (
            parent is None
            or parent.check_status().runtime_kind != "agent"
            or parent.check_status().session_id != session_id
        ):
            raise ShellJobError("Subagent parent runtime is unavailable.")

        with self._condition:
            for signature in signatures:
                manifest = self._require_session_job(signature, session_id)
                if not bool(manifest.get("detached")):
                    raise ShellJobError(f"Shell job is not detached: {signature}")
                if str(manifest.get("source_runtime_id") or "") != source_runtime_id:
                    raise ShellJobError(
                        f"Shell job was not started by this subagent: {signature}"
                    )
                if str(manifest.get("status")) in SHELL_JOB_TERMINAL_STATUSES:
                    raise ShellJobError(f"Shell job is already finished: {signature}")

        def commit() -> None:
            timestamp = utc_now_iso()
            with self._condition:
                for signature in signatures:
                    # Revalidate under the same lock used by completion dispatch. A
                    # job that won the race remains with the subagent; pretending it
                    # transferred would make its durable history false.
                    manifest = self._require_session_job(signature, session_id)
                    if str(manifest.get("status")) in SHELL_JOB_TERMINAL_STATUSES:
                        raise ShellJobError(
                            f"Shell job finished before handoff committed: {signature}"
                        )
                    self._write_json(
                        self._job_dir(signature) / "handoff.json",
                        {
                            "schema_version": 1,
                            "signature": signature,
                            "session_id": session_id,
                            "source_runtime_id": source_runtime_id,
                            "target_runtime_id": parent_runtime_id,
                            "summary": summary,
                            "created_at": timestamp,
                        },
                    )

        return {"parent_runtime_id": parent_runtime_id, "commit": commit}

    def _prepare_job(
        self,
        *,
        signature: str,
        session_id: str,
        source_runtime_id: str,
        notification_target_runtime_id: str,
        command: str,
        cwd: Path,
        detached: bool,
        turn_signature: str | None,
        max_runtime_seconds: float | None,
    ) -> tuple[dict[str, Any], bool]:
        path = self.store.register_job(signature, session_id)
        if path.exists():
            existing = self.load_manifest(signature)
            if str(existing["session_id"]) != session_id:
                raise ShellJobError("Shell signature belongs to another session.")
            if str(existing["command"]) != command:
                raise ShellJobError(
                    "Shell signature was already used for another command."
                )
            if bool(existing.get("detached")) != detached:
                raise ShellJobError(
                    "Shell signature was already used with another execution mode."
                )
            return existing, False
        self._admit_new(signature, session_id)
        # Listed before the spool exists, so a crash at any later point leaves an
        # entry for the next start to settle.
        self.store.open_entry(signature, session_id, detached=detached)
        timestamp = utc_now_iso()
        manifest: dict[str, Any] = {
            "schema_version": SHELL_JOB_SCHEMA_VERSION,
            "kind": "shell_job",
            "artifact_id": signature,
            "signature": signature,
            "session_id": session_id,
            "source_runtime_id": source_runtime_id,
            "notification_target_runtime_id": notification_target_runtime_id,
            "turn_signature": turn_signature,
            "command": command,
            "working_directory": str(cwd),
            "detached": detached,
            "status": "queued",
            "requested_at": timestamp,
            "started_at": None,
            "updated_at": timestamp,
            "heartbeat_at": None,
            "finished_at": None,
            "supervisor_pid": None,
            "command_pid": None,
            "return_code": None,
            "stdout_bytes": 0,
            "stderr_bytes": 0,
            "error": None,
            "notification": None,
            "heartbeat_interval_seconds": self.heartbeat_interval_seconds,
            "result_tail_bytes": self.result_tail_bytes,
            "max_runtime_seconds": max_runtime_seconds,
        }
        try:
            path.mkdir(parents=False, exist_ok=False)
            (path / "stdout.log").touch()
            (path / "stderr.log").touch()
            self.store.write_manifest(manifest)
        except Exception:
            self._release_tracking(signature)
            raise
        return manifest, True

    def _wait_until_started(
        self, signature: str, *, timeout: float
    ) -> dict[str, Any]:
        deadline = time.monotonic() + timeout
        while True:
            manifest = self.reconcile_live_health(self.load_manifest(signature))
            if str(manifest["status"]) in {
                "running",
                *SHELL_JOB_TERMINAL_STATUSES,
            }:
                return manifest
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ShellJobError("Shell job supervisor could not start.")
            with self._condition:
                self._condition.wait(
                    timeout=min(self.monitor_interval_seconds, remaining)
                )

    def _wait_foreground(
        self, signature: str, context: ToolExecutionContext
    ) -> ToolResult:
        stdout_offset = 0
        stderr_offset = 0
        remove_cancel = (
            context.cancellation.add_callback(
                lambda: self.request_cancel(
                    signature, "parent shell operation cancelled"
                )
            )
            if context.cancellation is not None
            else lambda: None
        )
        try:
            while True:
                manifest = self.reconcile_live_health(self.load_manifest(signature))
                if context.emit_stream is not None:
                    stdout_offset = self.emit_new_output(
                        signature, "stdout", stdout_offset, context.emit_stream
                    )
                    stderr_offset = self.emit_new_output(
                        signature, "stderr", stderr_offset, context.emit_stream
                    )
                if str(manifest["status"]) in SHELL_JOB_TERMINAL_STATUSES:
                    if context.emit_stream is not None:
                        self.emit_new_output(
                            signature, "stdout", stdout_offset, context.emit_stream
                        )
                        self.emit_new_output(
                            signature, "stderr", stderr_offset, context.emit_stream
                        )
                    return self._tool_result(signature, None)
                with self._condition:
                    self._condition.wait(timeout=self.monitor_interval_seconds)
        finally:
            remove_cancel()
            self._release_tracking(signature)

    def report_job_started(self, signature: str, conduit: Any) -> None:
        with self._condition:
            already_reported = signature in self._reported_starts
        if conduit is None or already_reported:
            return
        try:
            manifest = self.load_manifest(signature)
        except ShellJobError:
            return
        target = str(
            manifest.get("notification_target_runtime_id")
            or manifest.get("source_runtime_id")
            or ""
        )
        if not target:
            return
        from aiix.orchestration.ports import build_package

        with self._condition:
            self._reported_starts.add(signature)
            self._condition.notify_all()
        response = RequestResponse(
            signature_id=signature,
            stage=RequestStage.UPDATE,
            reporter_signature_id=signature,
            content={
                "text": "Shell job started: "
                + json.dumps(
                    {
                        "event": "detached_shell_job_started",
                        "signature": signature,
                        "status": str(manifest.get("status") or "running"),
                        "command": str(manifest.get("command") or ""),
                    },
                    ensure_ascii=False,
                    sort_keys=True,
                ),
                "success": True,
            },
        )
        conduit.get_port(target).send(
            build_package(
                AgentRuntimeModule.PortDataType.UPDATE,
                **response.to_dict(),
                type=AgentUpdateType.STATUS_UPDATE.value,
                role="user",
                origin="tool",
                info_id=f"info_job_started_{signature.removeprefix('sig_')}",
            )
        )

    def status(self, signature: str, *, session_id: str) -> dict[str, object]:
        manifest = self.reconcile_live_health(
            self._require_session_job(signature, session_id)
        )
        stdout_tail, stdout_truncated = self.store.tail(
            signature, "stdout", self.result_tail_bytes
        )
        stderr_tail, stderr_truncated = self.store.tail(
            signature, "stderr", self.result_tail_bytes
        )
        return {
            "signature": signature,
            "status": manifest["status"],
            "return_code": manifest.get("return_code"),
            "error": manifest.get("error"),
            "requested_at": manifest.get("requested_at"),
            "started_at": manifest.get("started_at"),
            "updated_at": manifest.get("updated_at"),
            "finished_at": manifest.get("finished_at"),
            "stdout_bytes": int(manifest.get("stdout_bytes") or 0),
            "stderr_bytes": int(manifest.get("stderr_bytes") or 0),
            "stdout_tail": stdout_tail,
            "stderr_tail": stderr_tail,
            "stdout_truncated": stdout_truncated,
            "stderr_truncated": stderr_truncated,
            "diagnostic": _failure_diagnostic(
                command=str(manifest.get("command") or ""), stderr=stderr_tail
            ),
        }

    def wait_status(
        self,
        signature: str,
        *,
        session_id: str,
        wait_seconds: float,
    ) -> dict[str, object]:
        deadline = time.monotonic() + max(0.0, min(wait_seconds, 30.0))
        while True:
            snapshot = self.status(signature, session_id=session_id)
            if snapshot["status"] in SHELL_JOB_TERMINAL_STATUSES:
                return snapshot
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return snapshot
            with self._condition:
                self._condition.wait(
                    timeout=min(self.monitor_interval_seconds, remaining)
                )

    def agent_status(self, signature: str, *, session_id: str) -> dict[str, object]:
        return _agent_job_status(self.status(signature, session_id=session_id))

    def wait_agent_status(
        self,
        signature: str,
        *,
        session_id: str,
        wait_seconds: float,
    ) -> dict[str, object]:
        return _agent_job_status(
            self.wait_status(
                signature,
                session_id=session_id,
                wait_seconds=wait_seconds,
            )
        )

    def read(
        self,
        signature: str,
        *,
        session_id: str,
        channel: str,
        offset: int,
        limit: int,
    ) -> dict[str, object]:
        self._require_session_job(signature, session_id)
        if channel not in {"stdout", "stderr"}:
            raise ShellJobError("Channel must be 'stdout' or 'stderr'.")
        resolved_offset = max(0, offset)
        resolved_limit = max(1, min(limit, 65536))
        path = self._job_dir(signature) / f"{channel}.log"
        size = path.stat().st_size
        with path.open("rb") as handle:
            handle.seek(min(resolved_offset, size))
            data = handle.read(resolved_limit)
        next_offset = min(resolved_offset, size) + len(data)
        return {
            "signature": signature,
            "channel": channel,
            "offset": resolved_offset,
            "next_offset": next_offset,
            "content": data.decode("utf-8", errors="replace"),
            "eof": next_offset >= size,
            "total_bytes": size,
        }

    def cancel(self, signature: str, *, session_id: str) -> dict[str, object]:
        snapshot = self.status(signature, session_id=session_id)
        if snapshot["status"] in SHELL_JOB_TERMINAL_STATUSES:
            return _agent_cancel_status(snapshot, already_finished=True)
        self.request_cancel(signature, "shell job cancelled")
        deadline = time.monotonic() + self.cancel_grace_seconds + 2.0
        while True:
            snapshot = self.status(signature, session_id=session_id)
            if snapshot["status"] in SHELL_JOB_TERMINAL_STATUSES:
                return _agent_cancel_status(snapshot, already_finished=False)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ShellJobError(
                    f"Could not confirm termination of shell job {signature}; "
                    f"current status is {snapshot['status']}."
                )
            with self._condition:
                self._condition.wait(
                    timeout=min(self.monitor_interval_seconds, remaining)
                )

    def cancel_session(self, session_id: str, reason: str = "session stopped") -> None:
        pending: list[str] = []
        for path in self.store.iter_manifest_paths():
            try:
                manifest = self._read_manifest_path(path)
            except ShellJobError:
                continue
            if (
                str(manifest.get("session_id")) == session_id
                and str(manifest.get("status")) not in SHELL_JOB_TERMINAL_STATUSES
            ):
                signature = str(manifest["signature"])
                self.request_cancel(signature, reason)
                pending.append(signature)
        deadline = time.monotonic() + self.cancel_grace_seconds + 2.0
        while pending and time.monotonic() < deadline:
            pending = [
                signature
                for signature in pending
                if str(self.load_manifest(signature)["status"])
                not in SHELL_JOB_TERMINAL_STATUSES
            ]
            if pending:
                with self._condition:
                    self._condition.wait(timeout=self.monitor_interval_seconds)

    def launch_supervisor(self, signature: str) -> None:
        manifest = self.load_manifest(signature)
        manifest["status"] = "starting"
        manifest["updated_at"] = utc_now_iso()
        self.store.write_manifest(manifest)
        runner = Path(__file__).with_name("shell_job_runner.py")
        subprocess.Popen(
            [sys.executable, str(runner), "--job-dir", str(self._job_dir(signature))],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=(
                subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0
            ),
            start_new_session=os.name != "nt",
        )

    def fail_start(self, signature: str, error: str) -> None:
        manifest = self.load_manifest(signature)
        timestamp = utc_now_iso()
        manifest.update(
            {
                "status": "failed",
                "error": error,
                "finished_at": timestamp,
                "updated_at": timestamp,
            }
        )
        self.store.persist_completion_notification(manifest)
        self.store.write_manifest(manifest)

    def request_cancel(self, signature: str, reason: str) -> None:
        (self._job_dir(signature) / "cancel.request").write_text(
            reason + "\n", encoding="utf-8"
        )

    def reconcile_live_health(self, manifest: dict[str, Any]) -> dict[str, Any]:
        if str(manifest.get("status")) in SHELL_JOB_TERMINAL_STATUSES:
            return manifest
        signature = str(manifest["signature"])
        heartbeat = _parse_timestamp(manifest.get("heartbeat_at"))
        supervisor_pid = _positive_int(manifest.get("supervisor_pid"))
        cancel_path = self._job_dir(signature) / "cancel.request"
        if str(manifest.get("status")) == "cancelling":
            updated_at = _parse_timestamp(manifest.get("updated_at"))
            cancelling_age = (
                (datetime.now(timezone.utc) - updated_at).total_seconds()
                if updated_at is not None
                else 0.0
            )
            if cancelling_age > self.cancel_grace_seconds:
                self._force_cancel(manifest)
                return self.load_manifest(signature)
        if cancel_path.exists() and supervisor_pid is not None:
            cancel_age = max(0.0, time.time() - cancel_path.stat().st_mtime)
            if not process_exists(supervisor_pid) or cancel_age > self.cancel_grace_seconds:
                self._force_cancel(manifest)
                return self.load_manifest(signature)
        if heartbeat is None or supervisor_pid is None:
            return manifest
        stale = (
            datetime.now(timezone.utc) - heartbeat
        ).total_seconds() > self.stale_after_seconds
        if stale and not process_exists(supervisor_pid):
            self.store.mark_lost(manifest, "Shell supervisor stopped unexpectedly.")
            return self.load_manifest(signature)
        return manifest

    def _force_cancel(self, manifest: dict[str, Any]) -> None:
        command_pid = _positive_int(manifest.get("command_pid"))
        supervisor_pid = _positive_int(manifest.get("supervisor_pid"))
        if command_pid is not None:
            _terminate_pid_tree(command_pid)
        if supervisor_pid is not None and process_exists(supervisor_pid):
            _terminate_pid_tree(supervisor_pid)
        self.store.mark_cancelled(
            manifest, str(manifest.get("error") or "Shell command interrupted.")
        )

    def emit_new_output(
        self,
        signature: str,
        channel: str,
        offset: int,
        emit: Callable[[str, str], None],
    ) -> int:
        path = self._job_dir(signature) / f"{channel}.log"
        try:
            size = path.stat().st_size
            if size <= offset:
                return offset
            with path.open("rb") as handle:
                handle.seek(offset)
                data = handle.read(min(65536, size - offset))
        except OSError:
            return offset
        if data:
            emit(channel, data.decode("utf-8", errors="replace"))
        return offset + len(data)

    def _tool_result(self, signature: str, monitor_error: str | None) -> ToolResult:
        manifest = self.load_manifest(signature)
        status = str(manifest["status"])
        snapshot = self.status(signature, session_id=str(manifest["session_id"]))
        stdout = str(snapshot.get("stdout_tail") or "")
        stderr = str(snapshot.get("stderr_tail") or "")
        error = None
        if status != "succeeded":
            error = str(
                manifest.get("error") or monitor_error or f"Shell job {status}."
            )
            diagnostic = str(snapshot.get("diagnostic") or "")
            if diagnostic:
                error = f"{error} {diagnostic}"
            else:
                stderr_lines = [
                    line.strip() for line in stderr.splitlines() if line.strip()
                ]
                if stderr_lines:
                    detail = stderr_lines[-1]
                    if detail not in error:
                        error = f"{error} {detail[:500]}"
        return ToolResult(
            tool_name="shell_command",
            success=status == "succeeded",
            return_code=_optional_int(manifest.get("return_code")),
            output={
                "command": manifest["command"],
                "working_directory": manifest["working_directory"],
                "stdout": stdout,
                "stderr": stderr,
                **snapshot,
            },
            error=error,
        )

    def _dispatch_completion(self, manifest: dict[str, Any]) -> bool:
        """Hand one pending completion notice to its agent; return whether it went."""

        if self._result_sink is None:
            return False
        with self._condition:
            session_open = str(manifest.get("session_id") or "") in self._open_sessions
        if not session_open:
            # Held until a frontend opens that session; its entry keeps it owed.
            return False
        notification = manifest.get("notification")
        if not isinstance(notification, dict) or notification.get("state") != "pending":
            return False
        notification_id = str(notification.get("notification_id") or "")
        if not notification_id or notification_id in self._queued_notifications:
            return False
        signature = str(manifest["signature"])
        with self._condition:
            handoff = self._read_json_optional(
                self._job_dir(signature) / "handoff.json"
            )
            target_runtime_id = str(notification.get("target_runtime_id") or "")
            if (
                isinstance(handoff, dict)
                and int(handoff.get("schema_version", 0)) == 1
                and str(handoff.get("signature") or "") == signature
                and str(handoff.get("session_id") or "")
                == str(manifest.get("session_id") or "")
                and str(handoff.get("source_runtime_id") or "")
                == str(manifest.get("source_runtime_id") or "")
            ):
                target_runtime_id = str(handoff.get("target_runtime_id") or "")
            self._queued_notifications.add(notification_id)
        try:
            accepted = self._result_sink(
                BackgroundResult(
                    session_id=str(manifest["session_id"]),
                    signature=signature,
                    reporter_signature=signature,
                    origin="tool",
                    content=self._format_completion_notification(manifest),
                    info_id=notification_id,
                    success=str(manifest.get("status")) == "succeeded",
                    target_runtime_id=target_runtime_id or None,
                )
            )
        except Exception:
            self._queued_notifications.discard(notification_id)
            raise
        # Legacy/local observers often return None after appending. Only an explicit
        # False means the addressed runtime refused the report and it must be retried.
        if accepted is False:
            self._queued_notifications.discard(notification_id)
            return False
        self.store.mark_notification_delivered(signature, notification_id)
        return True

    def _format_completion_notification(self, manifest: dict[str, Any]) -> str:
        signature = str(manifest["signature"])
        stdout_tail, stdout_truncated = self.store.tail(
            signature, "stdout", self.result_tail_bytes
        )
        stderr_tail, stderr_truncated = self.store.tail(
            signature, "stderr", self.result_tail_bytes
        )
        payload = {
            "event": "detached_shell_job_completed",
            **_agent_job_status(
                {
                    "signature": signature,
                    "status": manifest.get("status"),
                    "updated_at": manifest.get("updated_at"),
                    "finished_at": manifest.get("finished_at"),
                    "error": manifest.get("error"),
                    "stdout_tail": stdout_tail,
                    "stderr_tail": stderr_tail,
                    "stdout_truncated": stdout_truncated,
                    "stderr_truncated": stderr_truncated,
                    "diagnostic": _failure_diagnostic(
                        command=str(manifest.get("command") or ""),
                        stderr=stderr_tail,
                    ),
                }
            ),
        }
        return "Detached shell job completion:\n" + json.dumps(
            payload, ensure_ascii=False, sort_keys=True
        )


def _parse_timestamp(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)


def _owner_alive(entry: dict[str, Any]) -> bool:
    """Return whether another live AIIX process owns this monitor entry."""

    pid = _positive_int(entry.get("owner_pid"))
    return pid is not None and pid != os.getpid() and process_exists(pid)


def _positive_int(value: object) -> int | None:
    try:
        resolved = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return resolved if resolved > 0 else None


def _agent_job_status(snapshot: dict[str, object]) -> dict[str, object]:
    status = str(snapshot["status"])
    updated_at = (
        snapshot.get("finished_at")
        if status in SHELL_JOB_TERMINAL_STATUSES and snapshot.get("finished_at")
        else snapshot["updated_at"]
    )
    projected: dict[str, object] = {
        "signature": str(snapshot["signature"]),
        "status": status,
        "updated_at": str(updated_at),
    }
    stdout_tail = str(snapshot.get("stdout_tail") or "")
    if stdout_tail:
        projected["stdout_tail"] = stdout_tail
        if bool(snapshot.get("stdout_truncated")):
            projected["stdout_truncated"] = True
    stderr_tail = str(snapshot.get("stderr_tail") or "")
    if stderr_tail:
        projected["stderr_tail"] = stderr_tail
        if bool(snapshot.get("stderr_truncated")):
            projected["stderr_truncated"] = True
    error = str(snapshot.get("error") or "")
    if error:
        projected["error"] = error
    diagnostic = str(snapshot.get("diagnostic") or "")
    if diagnostic:
        projected["diagnostic"] = diagnostic
    return projected


def _agent_cancel_status(
    snapshot: dict[str, object], *, already_finished: bool
) -> dict[str, object]:
    status = str(snapshot["status"])
    content = (
        "finished_already"
        if already_finished and status == "succeeded"
        else "terminated_already"
        if already_finished
        else "terminated"
    )
    return {"signature": str(snapshot["signature"]), "content": content}


def _failure_diagnostic(*, command: str, stderr: str) -> str | None:
    if (
        os.name == "nt"
        and _WINDOWS_TIMEOUT_COMMAND.search(command)
        and _WINDOWS_TIMEOUT_STDIN_ERROR in stderr.lower()
    ):
        return _WINDOWS_TIMEOUT_DIAGNOSTIC
    return None


def _optional_int(value: object) -> int | None:
    try:
        return int(value) if value is not None else None  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


def _terminate_pid_tree(pid: int) -> None:
    if pid <= 0:
        return
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/PID", str(pid), "/T", "/F"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
                timeout=5.0,
            )
        except subprocess.TimeoutExpired:
            pass
        return
    try:
        os.killpg(pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    deadline = time.monotonic() + 2.0
    while process_exists(pid) and time.monotonic() < deadline:
        time.sleep(0.05)
    if process_exists(pid):
        try:
            os.killpg(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
