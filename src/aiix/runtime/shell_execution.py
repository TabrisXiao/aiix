"""Durable shell spool, detached Job Runtime module, and job control service."""

from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable

from aiix.domain.models import RuntimeRecord
from aiix.domain.protocol import new_message_id, utc_now_iso
from aiix.runtime.runtime_object import (
    RuntimeLostError,
    RuntimeOperationContext,
    RuntimeOperationKey,
)
from aiix.runtime.runtime_registry import RuntimeRegistry
from aiix.runtime.runtime_completion import BackgroundResult, BackgroundResultSink
from aiix.runtime.runtime_scheduler import RuntimeAdmissionError
from aiix.runtime.tool_registry import ToolExecutionContext, ToolResult
from aiix.storage.base import RuntimeRepository

if TYPE_CHECKING:
    from aiix.orchestration.session_service import SessionService

SHELL_JOB_SCHEMA_VERSION = 1
SHELL_JOB_TERMINAL_STATUSES = {"succeeded", "failed", "cancelled", "lost"}


def _runtime_status_for_job(job_status: str) -> str:
    """Project a job-manifest status onto the runtime status vocabulary.

    These are deliberately different vocabularies: the manifest describes the *job*
    and becomes the request's final response, while the runtime record describes the
    *runtime*. A finished job leaves its runtime `terminated` however the work went;
    only a job whose outcome is unknowable maps to the record-only `lost`.
    """

    return "lost" if job_status == "lost" else "terminated"
_WINDOWS_TIMEOUT_STDIN_ERROR = (
    "input redirection is not supported, exiting the process immediately."
)
_WINDOWS_TIMEOUT_COMMAND = re.compile(
    r"(?<![A-Za-z0-9_.])timeout(?:\.exe)?(?=\s|$)",
    re.IGNORECASE,
)
_WINDOWS_TIMEOUT_DIAGNOSTIC = (
    "AIIX runs shell commands with noninteractive standard input. Windows "
    "timeout.exe requires console input, so its 'Input redirection is not "
    "supported' message refers to disabled stdin; it is not caused by stdout "
    "redirection such as '> nul'. Use PowerShell Start-Sleep for delays."
)
_JOB_ID = re.compile(r"^runtime_job_[A-Za-z0-9_-]+$")


class ShellJobError(RuntimeError):
    """Report a durable job validation or execution failure."""


@dataclass(slots=True, frozen=True)
class ShellJobStart:
    """Return the accepted identity for a newly supervised job."""

    job_id: str
    runtime_id: str
    status: str
    status_path: str


class ShellJobModule:
    """Monitor one supervisor-backed command inside a child RuntimeObject."""

    def __init__(
        self,
        execution: "ShellExecutionUnit",
        job_id: str,
        *,
        launch_new: bool,
        detached: bool,
        emit_stream: Callable[[str, str], None] | None = None,
    ) -> None:
        self.execution = execution
        self.job_id = job_id
        self.launch_new = launch_new
        self.survive_shutdown = detached
        self.survive_parent_cancel = detached
        self.emit_stream = emit_stream
        self.launched = threading.Event()
        self.launch_error: str | None = None
        self.last_manifest: dict[str, Any] | None = None
        self._detach_requested = threading.Event()

    def run(self, context: RuntimeOperationContext, payload: object) -> dict[str, Any]:
        _ = payload
        try:
            if self.launch_new:
                self.execution.launch_supervisor(self.job_id)
            else:
                self.launched.set()
        except Exception as exc:  # noqa: BLE001
            self.launch_error = str(exc)
            self.execution.fail_start(self.job_id, self.launch_error)
            self.launched.set()
            raise

        stdout_offset = 0
        stderr_offset = 0
        cancellation_sent = False
        while True:
            if self._detach_requested.is_set():
                return {"job_id": self.job_id, "detached": True}
            if context.is_cancelled() and not cancellation_sent:
                self.execution.request_cancel(self.job_id, "runtime cancellation")
                cancellation_sent = True
            manifest = self.execution.load_manifest(self.job_id)
            manifest = self.execution.reconcile_live_health(manifest)
            self.last_manifest = dict(manifest)
            if not self.launched.is_set() and str(manifest["status"]) in {
                "running",
                *SHELL_JOB_TERMINAL_STATUSES,
            }:
                self.launched.set()
            if self.emit_stream is not None:
                stdout_offset = self.execution.emit_new_output(
                    self.job_id, "stdout", stdout_offset, self.emit_stream
                )
                stderr_offset = self.execution.emit_new_output(
                    self.job_id, "stderr", stderr_offset, self.emit_stream
                )
            status = str(manifest["status"])
            if status in SHELL_JOB_TERMINAL_STATUSES:
                if self.emit_stream is not None:
                    self.execution.emit_new_output(
                        self.job_id, "stdout", stdout_offset, self.emit_stream
                    )
                    self.execution.emit_new_output(
                        self.job_id, "stderr", stderr_offset, self.emit_stream
                    )
                if status == "cancelled":
                    context.cancellation.cancel()
                    return manifest
                if status in {"failed", "lost"}:
                    error_type = RuntimeLostError if status == "lost" else ShellJobError
                    raise error_type(
                        str(manifest.get("error") or f"Shell job {status}.")
                    )
                return manifest
            time.sleep(self.execution.monitor_interval_seconds)

    def cancel(self, context: RuntimeOperationContext, reason: str) -> None:
        context.cancellation.cancel()
        self.execution.request_cancel(self.job_id, reason)

    def detach(self, context: RuntimeOperationContext, reason: str) -> None:
        _ = (context, reason)
        self._detach_requested.set()

    def close(self, reason: str) -> None:
        _ = reason


class ShellExecutionUnit:
    """Own durable shell manifests and create/recover child Job Runtimes."""

    def __init__(
        self,
        temp_root: Path,
        runtime_registry: RuntimeRegistry,
        runtime_repository: RuntimeRepository,
        session_service: "SessionService",
        *,
        monitor_interval_seconds: float = 0.1,
        heartbeat_interval_seconds: float = 1.0,
        stale_after_seconds: float = 10.0,
        result_tail_bytes: int = 32768,
        default_max_runtime_seconds: float | None = None,
        cancel_grace_seconds: float = 5.0,
    ) -> None:
        self.jobs_root = (temp_root / "jobs").resolve()
        self.jobs_root.mkdir(parents=True, exist_ok=True)
        self.runtime_registry = runtime_registry
        self.runtime_repository = runtime_repository
        self.session_service = session_service
        self.monitor_interval_seconds = max(0.05, monitor_interval_seconds)
        self.heartbeat_interval_seconds = max(0.25, heartbeat_interval_seconds)
        self.stale_after_seconds = max(
            self.heartbeat_interval_seconds * 2,
            stale_after_seconds,
        )
        self.result_tail_bytes = max(1024, result_tail_bytes)
        self.default_max_runtime_seconds = default_max_runtime_seconds
        self.cancel_grace_seconds = max(0.25, cancel_grace_seconds)
        self._recoverable: dict[str, dict[str, Any]] = {}
        self._notification_lock = threading.RLock()
        self._result_sink: BackgroundResultSink | None = None
        self._queued_notifications: set[str] = set()

    def set_result_sink(self, sink: BackgroundResultSink) -> None:
        """Bind the conduit that reports finished job results to their requester."""

        self._result_sink = sink
        self.dispatch_pending_notifications()

    def dispatch_pending_notifications(self) -> None:
        """Queue every durable undelivered job completion once in this process."""

        for path in sorted(self.jobs_root.glob("*/job.json")):
            try:
                manifest = self._read_manifest_path(path)
            except ShellJobError:
                continue
            self._dispatch_completion(manifest)

    def prepare_startup_recovery(self) -> set[str]:
        """Reconcile manifests and return healthy job IDs for registry exemption."""

        self._recoverable.clear()
        for manifest_path in sorted(self.jobs_root.glob("*/job.json")):
            try:
                manifest = self._read_manifest_path(manifest_path)
                job_id = str(manifest["job_id"])
                status = str(manifest["status"])
                if status in SHELL_JOB_TERMINAL_STATUSES:
                    self._persist_completion_notification(manifest)
                    self._sync_terminal_runtime(manifest)
                    continue
                result = self._read_json_optional(manifest_path.parent / "result.json")
                if result is not None and str(result.get("status")) in SHELL_JOB_TERMINAL_STATUSES:
                    manifest.update(
                        {
                            "status": str(result["status"]),
                            "return_code": result.get("return_code"),
                            "error": result.get("error"),
                            "finished_at": result.get("finished_at"),
                            "updated_at": result.get("finished_at") or utc_now_iso(),
                        }
                    )
                    self._persist_completion_notification(manifest)
                    self._write_json(manifest_path, manifest)
                    self._sync_terminal_runtime(manifest)
                    continue
                supervisor_pid = _positive_int(manifest.get("supervisor_pid"))
                heartbeat = _parse_timestamp(manifest.get("heartbeat_at"))
                healthy = (
                    supervisor_pid is not None
                    and _process_exists(supervisor_pid)
                    and heartbeat is not None
                    and (datetime.now(timezone.utc) - heartbeat).total_seconds()
                    <= self.stale_after_seconds
                )
                if healthy:
                    self._recoverable[job_id] = manifest
                    continue
                self._mark_lost(manifest, "Shell supervisor stopped unexpectedly.")
            except Exception:  # noqa: BLE001
                # Invalid manifests stay on disk for diagnosis. If their runtime
                # record exists, generic startup reconciliation will mark it lost.
                continue
        return set(self._recoverable)

    def reattach_recovered_jobs(self) -> None:
        """Recreate monitor wrappers for healthy supervisors after reconciliation."""

        for job_id, manifest in tuple(self._recoverable.items()):
            session_id = str(manifest["session_id"])
            source_runtime_id = str(manifest["source_runtime_id"])
            signature = str(manifest["signature"])
            module = ShellJobModule(
                self,
                job_id,
                launch_new=False,
                detached=bool(manifest.get("detached", True)),
            )
            runtime = self.runtime_registry.create(
                runtime_kind="job",
                session_id=session_id,
                runtime_id=job_id,
                parent_runtime_id=source_runtime_id,
                signature=signature,
                module=module,
                persistent=False,
                admission_timeout=None,
            )
            admission = runtime.start_operation(
                RuntimeOperationKey(source_runtime_id, signature),
                None,
                on_result=lambda _result, recovered_job_id=job_id: (
                    self._dispatch_job_completion(recovered_job_id)
                ),
                on_error=lambda _exc, recovered_job_id=job_id: (
                    self._dispatch_job_completion(recovered_job_id)
                ),
                thread_name=f"aiix-job-monitor-{job_id}",
                admission_timeout=None,
            )
            if not admission:
                runtime.request_cancel(admission.message)
                self._mark_lost(manifest, admission.message)

    def execute_shell(
        self,
        payload: dict[str, object],
        context: ToolExecutionContext,
    ) -> ToolResult:
        """Start a foreground or detached job and return its normalized result."""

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
        session_id = str(context.session_id or "")
        source_runtime_id = str(context.source_runtime_id or "")
        if not session_id or not source_runtime_id or not context.signature:
            return ToolResult(
                tool_name="shell_command",
                success=False,
                error="Shell job execution requires session/runtime correlation.",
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

        detached = mode == "job"
        source_runtime = self.runtime_registry.get(source_runtime_id)
        notification_target_runtime_id = source_runtime_id
        if (
            detached
            and source_runtime is not None
            and source_runtime.check_status().runtime_kind == "subagent"
        ):
            # One-shot subagents may disappear before a detached job completes;
            # route the durable notice to the session-lifetime main agent.
            notification_target_runtime_id = self.session_service.get_session(
                session_id
            ).main_runtime_id
        raw_max_runtime = payload.get(
            "max_runtime_seconds",
            self.default_max_runtime_seconds,
        )
        try:
            max_runtime_seconds = (
                None if raw_max_runtime is None else float(raw_max_runtime)
            )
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
        job_id = new_message_id("runtime_job")
        module = ShellJobModule(
            self,
            job_id,
            launch_new=True,
            detached=detached,
            emit_stream=None if detached else context.emit_stream,
        )
        try:
            runtime = self.runtime_registry.create(
                runtime_kind="job",
                session_id=session_id,
                runtime_id=job_id,
                parent_runtime_id=source_runtime_id,
                signature=context.signature,
                module=module,
                persistent=False,
                admission_timeout=None,
            )
        except RuntimeAdmissionError as exc:
            return ToolResult(
                tool_name="shell_command",
                success=False,
                error=exc.admission.message,
            )
        manifest = {
            "schema_version": SHELL_JOB_SCHEMA_VERSION,
            "job_id": job_id,
            "runtime_id": job_id,
            "session_id": session_id,
            "source_runtime_id": source_runtime_id,
            "notification_target_runtime_id": notification_target_runtime_id,
            "turn_signature": context.turn_signature,
            "signature": context.signature,
            "command": command,
            "working_directory": str(cwd),
            "detached": detached,
            "status": "queued",
            "requested_at": utc_now_iso(),
            "started_at": None,
            "updated_at": utc_now_iso(),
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
        job_dir = self._job_dir(job_id)
        artifact_guard = self.runtime_registry.artifact_guard
        artifact_guard.activate(job_dir)
        try:
            self.session_service.register_runtime(session_id, job_id)
            job_dir.mkdir(parents=False, exist_ok=False)
            (job_dir / "stdout.log").touch()
            (job_dir / "stderr.log").touch()
            self._write_json(job_dir / "job.json", manifest)
        except Exception as exc:  # noqa: BLE001
            runtime.request_cancel("shell job setup failed")
            self.runtime_registry.remove_terminal(job_id)
            artifact_guard.deactivate(job_dir)
            return ToolResult(
                tool_name="shell_command",
                success=False,
                error=f"Shell job setup failed: {exc}",
            )

        finished = threading.Event()
        runtime_error: list[str] = []
        def monitor_completed(_result: object) -> None:
            finished.set()
            if detached:
                self._dispatch_job_completion(job_id)

        def monitor_failed(exc: BaseException) -> None:
            runtime_error.append(str(exc))
            finished.set()
            if detached:
                self._dispatch_job_completion(job_id)

        started = runtime.start_operation(
            RuntimeOperationKey(source_runtime_id, context.signature),
            None,
            on_result=monitor_completed,
            on_error=monitor_failed,
            thread_name=f"aiix-job-monitor-{job_id}",
            admission_timeout=None,
        )
        launched = started and module.launched.wait(timeout=10.0)
        if not launched or module.launch_error:
            error = (
                module.launch_error
                or (started.message if not started else None)
                or "Shell job supervisor could not start."
            )
            self.runtime_registry.cancel_runtime(job_id, error)
            artifact_guard.deactivate(job_dir)
            return ToolResult(tool_name="shell_command", success=False, error=error)

        if detached:
            try:
                snapshot = self.status(job_id, session_id=session_id)
                return ToolResult(
                    tool_name="shell_command",
                    success=True,
                    output=_agent_job_status(snapshot),
                    yield_after_append=True,
                )
            finally:
                artifact_guard.deactivate(job_dir)

        remove_cancel = (
            context.cancellation.add_callback(
                lambda: self.runtime_registry.cancel_runtime(
                    job_id,
                    "parent shell operation cancelled",
                )
            )
            if context.cancellation is not None
            else lambda: None
        )
        try:
            finished.wait()
            monitor_error = runtime_error[0] if runtime_error else None
            if monitor_error is not None:
                self._settle_failed_foreground_monitor(
                    job_id,
                    monitor_error,
                    module.last_manifest,
                )
            runtime.wait(timeout=5.0)
            # Capture the durable result before removing the runtime or allowing
            # retention to consider its job directory. A foreground call must
            # never return while its command is still running in the background.
            return self._tool_result(job_id, monitor_error)
        finally:
            remove_cancel()
            self.runtime_registry.remove_terminal(job_id)
            artifact_guard.deactivate(job_dir)

    def status(self, job_id: str, *, session_id: str) -> dict[str, object]:
        manifest = self._require_session_job(job_id, session_id)
        manifest = self.reconcile_live_health(manifest)
        if str(manifest["status"]) in SHELL_JOB_TERMINAL_STATUSES:
            self._sync_terminal_runtime(manifest)
        stdout_tail, stdout_truncated = self._tail(job_id, "stdout", self.result_tail_bytes)
        stderr_tail, stderr_truncated = self._tail(job_id, "stderr", self.result_tail_bytes)
        diagnostic = _failure_diagnostic(
            command=str(manifest.get("command") or ""),
            stderr=stderr_tail,
        )
        return {
            "job_id": job_id,
            "runtime_id": job_id,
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
            "diagnostic": diagnostic,
        }

    def _mark_notification_delivered(self, job_id: str, notification_id: str) -> None:
        """Durably retire one notification so a restart never replays it.

        Submission happens before this write. If the process stops in between, the
        notification stays `pending` and is re-submitted on the next start; the
        deterministic `info_id` keeps the session's persistence idempotent, so the
        transcript never gains a duplicate.
        """

        with self._notification_lock:
            try:
                path = self._job_dir(job_id) / "job.json"
                current = self._read_manifest_path(path)
            except ShellJobError:
                return
            notification = current.get("notification")
            if (
                not isinstance(notification, dict)
                or notification.get("notification_id") != notification_id
                or notification.get("state") != "pending"
            ):
                return
            notification["state"] = "delivered"
            notification["delivered_at"] = utc_now_iso()
            current["notification"] = notification
            current["updated_at"] = utc_now_iso()
            self._write_json(path, current)

    def _dispatch_job_completion(self, job_id: str) -> None:
        """Load and queue one terminal manifest after its monitor settles."""

        try:
            self._dispatch_completion(self.load_manifest(job_id))
        except ShellJobError:
            return

    def _dispatch_completion(self, manifest: dict[str, Any]) -> None:
        """Report one durable pending completion as the request's final response."""

        if self._result_sink is None:
            return
        notification = manifest.get("notification")
        if (
            not isinstance(notification, dict)
            or notification.get("state") != "pending"
        ):
            return
        notification_id = str(notification.get("notification_id") or "")
        if not notification_id or notification_id in self._queued_notifications:
            return
        self._queued_notifications.add(notification_id)
        try:
            self._result_sink(
                BackgroundResult(
                    session_id=str(manifest["session_id"]),
                    signature=str(manifest["signature"]),
                    runtime_id=str(manifest["runtime_id"]),
                    origin="tool",
                    content=self._format_completion_notification(manifest),
                    info_id=notification_id,
                    success=str(manifest.get("status")) == "succeeded",
                )
            )
        except Exception:
            self._queued_notifications.discard(notification_id)
            raise
        self._mark_notification_delivered(str(manifest["job_id"]), notification_id)

    def wait_status(
        self,
        job_id: str,
        *,
        session_id: str,
        wait_seconds: float,
    ) -> dict[str, object]:
        deadline = time.monotonic() + max(0.0, min(wait_seconds, 30.0))
        while True:
            snapshot = self.status(job_id, session_id=session_id)
            if snapshot["status"] in SHELL_JOB_TERMINAL_STATUSES:
                return snapshot
            if time.monotonic() >= deadline:
                return snapshot
            time.sleep(min(self.monitor_interval_seconds, max(0.0, deadline - time.monotonic())))

    def agent_status(self, job_id: str, *, session_id: str) -> dict[str, object]:
        """Return a concise job snapshot suitable for model context."""

        return _agent_job_status(self.status(job_id, session_id=session_id))

    def wait_agent_status(
        self,
        job_id: str,
        *,
        session_id: str,
        wait_seconds: float,
    ) -> dict[str, object]:
        """Wait for a job and return only agent-relevant state."""

        return _agent_job_status(
            self.wait_status(
                job_id,
                session_id=session_id,
                wait_seconds=wait_seconds,
            )
        )

    def read(
        self,
        job_id: str,
        *,
        session_id: str,
        channel: str,
        offset: int,
        limit: int,
    ) -> dict[str, object]:
        self._require_session_job(job_id, session_id)
        if channel not in {"stdout", "stderr"}:
            raise ShellJobError("Channel must be 'stdout' or 'stderr'.")
        resolved_offset = max(0, offset)
        resolved_limit = max(1, min(limit, 65536))
        path = self._job_dir(job_id) / f"{channel}.log"
        size = path.stat().st_size
        with path.open("rb") as handle:
            handle.seek(min(resolved_offset, size))
            data = handle.read(resolved_limit)
        next_offset = min(resolved_offset, size) + len(data)
        return {
            "job_id": job_id,
            "channel": channel,
            "offset": resolved_offset,
            "next_offset": next_offset,
            "content": data.decode("utf-8", errors="replace"),
            "eof": next_offset >= size,
            "total_bytes": size,
        }

    def cancel(self, job_id: str, *, session_id: str) -> dict[str, object]:
        snapshot = self.status(job_id, session_id=session_id)
        if snapshot["status"] in SHELL_JOB_TERMINAL_STATUSES:
            return _agent_cancel_status(snapshot, already_finished=True)

        runtime = self.runtime_registry.get(job_id)
        if runtime is not None:
            self.runtime_registry.cancel_runtime(job_id, "shell job cancelled")
        else:
            self.request_cancel(job_id, "shell job cancelled")

        deadline = time.monotonic() + self.cancel_grace_seconds + 2.0
        while True:
            snapshot = self.status(job_id, session_id=session_id)
            if snapshot["status"] in SHELL_JOB_TERMINAL_STATUSES:
                return _agent_cancel_status(snapshot, already_finished=False)
            if time.monotonic() >= deadline:
                raise ShellJobError(
                    f"Could not confirm termination of shell job {job_id}; "
                    f"current status is {snapshot['status']}."
                )
            time.sleep(
                min(
                    self.monitor_interval_seconds,
                    max(0.0, deadline - time.monotonic()),
                )
            )

    def launch_supervisor(self, job_id: str) -> None:
        manifest = self.load_manifest(job_id)
        manifest["status"] = "starting"
        manifest["updated_at"] = utc_now_iso()
        self._write_json(self._job_dir(job_id) / "job.json", manifest)
        runner = Path(__file__).with_name("shell_job_runner.py")
        subprocess.Popen(
            [sys.executable, str(runner), "--job-dir", str(self._job_dir(job_id))],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=(
                subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0
            ),
            start_new_session=os.name != "nt",
        )

    def fail_start(self, job_id: str, error: str) -> None:
        manifest = self.load_manifest(job_id)
        timestamp = utc_now_iso()
        manifest.update(
            {
                "status": "failed",
                "error": error,
                "finished_at": timestamp,
                "updated_at": timestamp,
            }
        )
        self._write_json(self._job_dir(job_id) / "job.json", manifest)

    def request_cancel(self, job_id: str, reason: str) -> None:
        job_dir = self._job_dir(job_id)
        (job_dir / "cancel.request").write_text(reason + "\n", encoding="utf-8")

    def load_manifest(self, job_id: str) -> dict[str, Any]:
        return self._read_manifest_path(self._job_dir(job_id) / "job.json")

    def reconcile_live_health(self, manifest: dict[str, Any]) -> dict[str, Any]:
        """Turn an expired supervisor heartbeat into a durable lost outcome."""

        if str(manifest.get("status")) in SHELL_JOB_TERMINAL_STATUSES:
            return manifest
        heartbeat = _parse_timestamp(manifest.get("heartbeat_at"))
        supervisor_pid = _positive_int(manifest.get("supervisor_pid"))
        cancel_path = self._job_dir(str(manifest["job_id"])) / "cancel.request"
        if str(manifest.get("status")) == "cancelling":
            updated_at = _parse_timestamp(manifest.get("updated_at"))
            cancelling_age = (
                (datetime.now(timezone.utc) - updated_at).total_seconds()
                if updated_at is not None
                else 0.0
            )
            if cancelling_age > self.cancel_grace_seconds:
                command_pid = _positive_int(manifest.get("command_pid"))
                if command_pid is not None:
                    _terminate_pid_tree(command_pid)
                if supervisor_pid is not None:
                    _terminate_pid_tree(supervisor_pid)
                self._mark_cancelled(
                    manifest,
                    str(manifest.get("error") or "Shell command interrupted."),
                )
                return self.load_manifest(str(manifest["job_id"]))
        if cancel_path.exists() and supervisor_pid is not None:
            cancel_age = max(0.0, time.time() - cancel_path.stat().st_mtime)
            if not _process_exists(supervisor_pid) or cancel_age > self.cancel_grace_seconds:
                command_pid = _positive_int(manifest.get("command_pid"))
                if command_pid is not None:
                    _terminate_pid_tree(command_pid)
                if _process_exists(supervisor_pid):
                    _terminate_pid_tree(supervisor_pid)
                self._mark_cancelled(manifest, "Shell command interrupted.")
                return self.load_manifest(str(manifest["job_id"]))
        if heartbeat is None or supervisor_pid is None:
            return manifest
        stale = (
            datetime.now(timezone.utc) - heartbeat
        ).total_seconds() > self.stale_after_seconds
        if stale and not _process_exists(supervisor_pid):
            self._mark_lost(manifest, "Shell supervisor stopped unexpectedly.")
            return self.load_manifest(str(manifest["job_id"]))
        return manifest

    def emit_new_output(
        self,
        job_id: str,
        channel: str,
        offset: int,
        emit: Callable[[str, str], None],
    ) -> int:
        path = self._job_dir(job_id) / f"{channel}.log"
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

    def _tool_result(self, job_id: str, monitor_error: str | None) -> ToolResult:
        manifest = self.load_manifest(job_id)
        status = str(manifest["status"])
        snapshot = self.status(job_id, session_id=str(manifest["session_id"]))
        stdout = str(snapshot.get("stdout_tail") or "")
        stderr = str(snapshot.get("stderr_tail") or "")
        error = None
        if status != "succeeded":
            error = str(manifest.get("error") or monitor_error or f"Shell job {status}.")
            diagnostic = str(snapshot.get("diagnostic") or "")
            if diagnostic:
                error = f"{error} {diagnostic}"
            else:
                stderr_lines = [line.strip() for line in stderr.splitlines() if line.strip()]
                if stderr_lines:
                    stderr_detail = stderr_lines[-1]
                    if stderr_detail not in error:
                        error = f"{error} {stderr_detail[:500]}"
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

    def _settle_failed_foreground_monitor(
        self,
        job_id: str,
        monitor_error: str,
        last_manifest: dict[str, Any] | None,
    ) -> None:
        """Cancel and settle a live command if its foreground monitor stops.

        The supervisor is intentionally independent so detached jobs survive an
        AIIX process restart. That same property must not silently turn a failed
        foreground monitor into a detached job. Terminal command failures need
        no extra action; a nonterminal command receives a durable cancellation
        request and is reconciled before the tool result is returned.
        """

        try:
            manifest = self.load_manifest(job_id)
        except ShellJobError:
            manifest = dict(last_manifest) if last_manifest is not None else None
        if manifest is None:
            raise ShellJobError(
                f"Foreground shell monitor stopped and its job state is unreadable: "
                f"{monitor_error}"
            )
        if str(manifest["status"]) in SHELL_JOB_TERMINAL_STATUSES:
            return
        self.request_cancel(
            job_id,
            f"Foreground shell monitor stopped: {monitor_error}",
        )
        deadline = time.monotonic() + self.cancel_grace_seconds + 2.0
        while True:
            try:
                manifest = self.reconcile_live_health(self.load_manifest(job_id))
                last_manifest = dict(manifest)
            except ShellJobError:
                manifest = (
                    dict(last_manifest) if last_manifest is not None else manifest
                )
            if str(manifest["status"]) in SHELL_JOB_TERMINAL_STATUSES:
                return
            if time.monotonic() >= deadline:
                command_pid = _positive_int(manifest.get("command_pid"))
                supervisor_pid = _positive_int(manifest.get("supervisor_pid"))
                if command_pid is not None:
                    _terminate_pid_tree(command_pid)
                if supervisor_pid is not None and _process_exists(supervisor_pid):
                    _terminate_pid_tree(supervisor_pid)
                self._mark_cancelled(
                    manifest,
                    f"Foreground shell monitor stopped: {monitor_error}",
                )
                return
            time.sleep(self.monitor_interval_seconds)

    def _require_session_job(self, job_id: str, session_id: str) -> dict[str, Any]:
        manifest = self.load_manifest(job_id)
        if str(manifest["session_id"]) != session_id:
            raise ShellJobError("Shell job does not belong to the active session.")
        return manifest

    def _read_manifest_path(self, path: Path) -> dict[str, Any]:
        resolved = path.resolve()
        if resolved.parent.parent != self.jobs_root:
            raise ShellJobError("Shell job path escapes the jobs root.")
        payload = self._read_json_required(resolved)
        if int(payload.get("schema_version", 0)) != SHELL_JOB_SCHEMA_VERSION:
            raise ShellJobError("Unsupported shell job schema version.")
        job_id = str(payload.get("job_id", ""))
        if not _JOB_ID.fullmatch(job_id) or resolved.parent.name != job_id:
            raise ShellJobError("Invalid shell job identity.")
        if str(payload.get("runtime_id")) != job_id:
            raise ShellJobError("Shell job runtime identity does not match job_id.")
        if str(payload.get("status")) not in {
            "queued",
            "starting",
            "running",
            "cancelling",
            *SHELL_JOB_TERMINAL_STATUSES,
        }:
            raise ShellJobError("Invalid shell job status.")
        return payload

    def _job_dir(self, job_id: str) -> Path:
        if not _JOB_ID.fullmatch(job_id):
            raise ShellJobError("Invalid shell job ID.")
        path = (self.jobs_root / job_id).resolve()
        if path.parent != self.jobs_root:
            raise ShellJobError("Shell job path escapes the jobs root.")
        return path

    def _mark_lost(self, manifest: dict[str, Any], error: str) -> None:
        timestamp = utc_now_iso()
        manifest.update(
            {
                "status": "lost",
                "error": error,
                "finished_at": timestamp,
                "updated_at": timestamp,
            }
        )
        self._persist_completion_notification(manifest)
        self._write_json(self._job_dir(str(manifest["job_id"])) / "job.json", manifest)

    def _mark_cancelled(self, manifest: dict[str, Any], error: str) -> None:
        timestamp = utc_now_iso()
        job_id = str(manifest["job_id"])
        manifest.update(
            {
                "status": "cancelled",
                "error": error,
                "finished_at": timestamp,
                "updated_at": timestamp,
            }
        )
        self._persist_completion_notification(manifest)
        job_dir = self._job_dir(job_id)
        self._write_json(job_dir / "job.json", manifest)
        self._write_json(
            job_dir / "result.json",
            {
                "job_id": job_id,
                "runtime_id": job_id,
                "status": "cancelled",
                "return_code": manifest.get("return_code"),
                "requested_at": manifest.get("requested_at"),
                "started_at": manifest.get("started_at"),
                "finished_at": timestamp,
                "duration_seconds": None,
                "stdout_bytes": (job_dir / "stdout.log").stat().st_size,
                "stderr_bytes": (job_dir / "stderr.log").stat().st_size,
                "error": error,
            },
        )

    def _sync_terminal_runtime(self, manifest: dict[str, Any]) -> None:
        runtime_id = str(manifest["runtime_id"])
        status = _runtime_status_for_job(str(manifest["status"]))
        record = self.runtime_repository.load(runtime_id)
        if record is None:
            record = RuntimeRecord(
                runtime_id=runtime_id,
                runtime_kind="job",
                session_id=str(manifest["session_id"]),
                parent_runtime_id=str(manifest["source_runtime_id"]),
                signature=str(manifest["signature"]),
                status=status,
                created_at=str(manifest.get("requested_at") or utc_now_iso()),
                updated_at=str(manifest.get("updated_at") or utc_now_iso()),
            )
        else:
            record.status = status
            record.updated_at = str(manifest.get("updated_at") or utc_now_iso())
        self.runtime_repository.save(record)

    @staticmethod
    def _persist_completion_notification(manifest: dict[str, Any]) -> None:
        """Add a durable pending notice only for accepted detached jobs."""

        if not bool(manifest.get("detached")):
            return
        existing = manifest.get("notification")
        if isinstance(existing, dict) and existing.get("notification_id"):
            return
        job_id = str(manifest["job_id"])
        manifest["notification"] = {
            "notification_id": f"info_job_completion_{job_id.removeprefix('runtime_job_')}",
            "state": "pending",
            "target_runtime_id": str(
                manifest.get("notification_target_runtime_id")
                or manifest["source_runtime_id"]
            ),
            "created_at": str(manifest.get("finished_at") or utc_now_iso()),
            "delivered_at": None,
        }

    def _format_completion_notification(self, manifest: dict[str, Any]) -> str:
        """Build bounded backend context for one detached job completion."""

        job_id = str(manifest["job_id"])
        stdout_tail, stdout_truncated = self._tail(job_id, "stdout", self.result_tail_bytes)
        stderr_tail, stderr_truncated = self._tail(job_id, "stderr", self.result_tail_bytes)
        diagnostic = _failure_diagnostic(
            command=str(manifest.get("command") or ""),
            stderr=stderr_tail,
        )
        snapshot: dict[str, object] = {
            "job_id": job_id,
            "status": manifest.get("status"),
            "updated_at": manifest.get("updated_at"),
            "finished_at": manifest.get("finished_at"),
            "error": manifest.get("error"),
            "stdout_tail": stdout_tail,
            "stderr_tail": stderr_tail,
            "stdout_truncated": stdout_truncated,
            "stderr_truncated": stderr_truncated,
            "diagnostic": diagnostic,
        }
        payload = {
            "event": "detached_shell_job_completed",
            **_agent_job_status(snapshot),
        }
        return "Detached shell job completion:\n" + json.dumps(
            payload, ensure_ascii=False, sort_keys=True
        )

    def _tail(self, job_id: str, channel: str, limit: int) -> tuple[str, bool]:
        path = self._job_dir(job_id) / f"{channel}.log"
        size = path.stat().st_size
        with path.open("rb") as handle:
            handle.seek(max(0, size - limit))
            data = handle.read(limit)
        return data.decode("utf-8", errors="replace"), size > limit

    @staticmethod
    def _read_json_optional(path: Path) -> dict[str, Any] | None:
        try:
            with path.open("r", encoding="utf-8") as handle:
                payload = json.load(handle)
        except (OSError, json.JSONDecodeError):
            return None
        return payload if isinstance(payload, dict) else None

    @staticmethod
    def _read_json_required(path: Path) -> dict[str, Any]:
        """Read required JSON through short atomic-replace sharing races.

        Windows can briefly deny a reader while another process replaces the
        manifest. A decode failure is also retryable because older or external
        filesystems may expose a short write window. Neither condition means the
        durable job disappeared.
        """

        last_error: OSError | json.JSONDecodeError | None = None
        saw_existing_file = False
        for attempt in range(20):
            try:
                with path.open("r", encoding="utf-8") as handle:
                    payload = json.load(handle)
                if not isinstance(payload, dict):
                    raise ShellJobError(
                        f"Shell job manifest must contain an object: {path.parent.name}"
                    )
                return payload
            except FileNotFoundError as exc:
                last_error = exc
            except (OSError, json.JSONDecodeError) as exc:
                saw_existing_file = True
                last_error = exc
            if attempt < 19:
                time.sleep(0.02)

        job_id = path.parent.name
        if not saw_existing_file and isinstance(last_error, FileNotFoundError):
            raise ShellJobError(f"Shell job manifest was not found: {job_id}") from last_error
        detail = str(last_error) if last_error is not None else "unknown read failure"
        raise ShellJobError(
            f"Shell job manifest could not be read: {job_id}: {detail}"
        ) from last_error

    @staticmethod
    def _write_json(path: Path, payload: dict[str, Any]) -> None:
        temporary = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        with temporary.open("w", encoding="utf-8", newline="\n") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        _replace_with_retry(temporary, path)


def _parse_timestamp(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)


def _replace_with_retry(source: Path, target: Path) -> None:
    """Complete an atomic replace despite short Windows sharing violations."""

    for attempt in range(20):
        try:
            os.replace(source, target)
            return
        except PermissionError:
            if attempt == 19:
                raise
            time.sleep(0.02)


def _positive_int(value: object) -> int | None:
    try:
        resolved = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return resolved if resolved > 0 else None


def _agent_job_status(snapshot: dict[str, object]) -> dict[str, object]:
    """Project an internal job snapshot into concise model-facing state."""

    status = str(snapshot["status"])
    updated_at = (
        snapshot.get("finished_at")
        if status in SHELL_JOB_TERMINAL_STATUSES and snapshot.get("finished_at")
        else snapshot["updated_at"]
    )
    projected: dict[str, object] = {
        "job_id": str(snapshot["job_id"]),
        "status": status,
        "updated_at": str(updated_at),
    }
    stdout_tail = str(snapshot.get("stdout_tail") or "")
    if stdout_tail:
        projected["stdout_tail"] = stdout_tail
        if bool(snapshot.get("stdout_truncated")):
            projected["stdout_truncated"] = True

    error = str(snapshot.get("error") or "")
    diagnostic = str(snapshot.get("diagnostic") or "")
    stderr_tail = str(snapshot.get("stderr_tail") or "")
    if error:
        detail = diagnostic
        if not detail:
            stderr_lines = [line.strip() for line in stderr_tail.splitlines() if line.strip()]
            detail = stderr_lines[-1] if stderr_lines else ""
        if detail and detail not in error:
            error = f"{error} {detail[:500]}"
        projected["error"] = error
    elif diagnostic:
        projected["error"] = diagnostic
    elif stderr_tail:
        projected["stderr_tail"] = stderr_tail
        if bool(snapshot.get("stderr_truncated")):
            projected["stderr_truncated"] = True
    return projected


def _agent_cancel_status(
    snapshot: dict[str, object],
    *,
    already_finished: bool,
) -> dict[str, object]:
    """Return the operation-specific result of one cancellation request."""

    job_status = str(snapshot["status"])
    if already_finished:
        content = (
            "terminated_already" if job_status == "cancelled" else "finished_already"
        )
    else:
        content = "terminated" if job_status == "cancelled" else "finished_already"
    return {
        "job_id": str(snapshot["job_id"]),
        "content": content,
    }


def _failure_diagnostic(*, command: str, stderr: str) -> str | None:
    """Clarify known shell errors whose native wording hides the real cause."""

    if (
        os.name == "nt"
        and _WINDOWS_TIMEOUT_STDIN_ERROR in stderr.casefold()
        and _WINDOWS_TIMEOUT_COMMAND.search(command)
    ):
        return _WINDOWS_TIMEOUT_DIAGNOSTIC
    return None


def _optional_int(value: object) -> int | None:
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


def _process_exists(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def _terminate_pid_tree(pid: int) -> None:
    """Best-effort process-tree termination for orphaned cancellation recovery."""

    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/PID", str(pid), "/T", "/F"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
        return
    try:
        os.killpg(pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
