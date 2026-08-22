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
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable

from aiix.domain.models import REVIVABLE_RUNTIME_KINDS, RuntimeRecord
from aiix.domain.protocol import new_message_id, utc_now_iso
from aiix.runtime.runtime_object import (
    RuntimeLostError,
    RuntimeOperationContext,
    RuntimeOperationKey,
)
from aiix.runtime.runtime_modules import AgentRuntimeModule, StandbyToolModule
from aiix.runtime.runtime_registry import RuntimeRegistry
from aiix.runtime.runtime_completion import BackgroundResult, BackgroundResultSink
from aiix.runtime.agent_update import AgentUpdateType
from aiix.runtime.runtime_request import RequestResponse, RequestStage
from aiix.runtime.runtime_scheduler import RuntimeAdmissionError
from aiix.runtime.shell_job_store import ShellJobStore, process_exists
from aiix.runtime.tool_registry import ToolExecutionContext, ToolResult
from aiix.storage.base import RuntimeRepository

if TYPE_CHECKING:
    from aiix.orchestration.session_service import SessionService
    from aiix.runtime.runtime_object import RuntimeObject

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

    class PortDataType(str, Enum):
        """Packages accepted by a shell-job runtime module."""

        START = "shell_job.start"
        QUERY = "shell_job.query"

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
        self._reported_start = False

    def run(self, context: RuntimeOperationContext, payload: object) -> dict[str, Any]:
        # A job runtime created through `conduit.create_runtime("job")` exists before its
        # work is known, so the spec arrives here in the package. A reattached or
        # service-created job already has its manifest on disk and passes nothing.
        if isinstance(payload, dict) and payload:
            try:
                self.execution.prepare_job_from_spec(self.job_id, payload)
            except Exception as exc:  # noqa: BLE001
                self.launch_error = str(exc)
                self.launched.set()
                raise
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
                # Report the start once, and only for a detached job: a foreground
                # caller is still blocked on the result and learns nothing from being
                # told the thing it is waiting for has begun.
                if self.survive_shutdown and not self._reported_start:
                    self._reported_start = True
                    self.execution.report_job_started(self.job_id, context.conduit)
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
        # Durable state lives in the store, not here. This unit runs jobs; the store
        # remembers them, and outlives any runtime that ran one.
        self.store = ShellJobStore(
            temp_root,
            runtime_repository,
            heartbeat_interval_seconds=heartbeat_interval_seconds,
            stale_after_seconds=stale_after_seconds,
            result_tail_bytes=result_tail_bytes,
        )
        self.runtime_registry = runtime_registry
        self.runtime_repository = runtime_repository
        self.session_service = session_service
        self.monitor_interval_seconds = max(0.05, monitor_interval_seconds)
        self.default_max_runtime_seconds = default_max_runtime_seconds
        self.cancel_grace_seconds = max(0.25, cancel_grace_seconds)
        self._recoverable: dict[str, dict[str, Any]] = {}
        self._result_sink: BackgroundResultSink | None = None
        self._queued_notifications: set[str] = set()

    # -- Durable state, owned by the store -------------------------------------

    @property
    def jobs_root(self) -> Path:
        """Return the spool root. The store owns the layout."""

        return self.store.jobs_root

    @property
    def heartbeat_interval_seconds(self) -> float:
        """Return the heartbeat cadence a supervisor is expected to keep."""

        return self.store.heartbeat_interval_seconds

    @property
    def stale_after_seconds(self) -> float:
        """Return how long a silent supervisor may go before it counts as gone."""

        return self.store.stale_after_seconds

    @property
    def result_tail_bytes(self) -> int:
        """Return the bounded output tail size kept for results."""

        return self.store.result_tail_bytes

    def load_manifest(self, job_id: str) -> dict[str, Any]:
        """Return one validated manifest by job id."""

        return self.store.load_manifest(job_id)

    def _read_manifest_path(self, path: Path) -> dict[str, Any]:
        return self.store.read_manifest_path(path)

    def _job_dir(self, job_id: str) -> Path:
        return self.store.job_dir(job_id)

    def _require_session_job(self, job_id: str, session_id: str) -> dict[str, Any]:
        return self.store.require_session_job(job_id, session_id)

    def _mark_lost(self, manifest: dict[str, Any], error: str) -> None:
        self.store.mark_lost(manifest, error)

    def _mark_cancelled(self, manifest: dict[str, Any], error: str) -> None:
        self.store.mark_cancelled(manifest, error)

    def _sync_terminal_runtime(self, manifest: dict[str, Any]) -> None:
        self.store.sync_terminal_runtime(manifest)

    def _mark_notification_delivered(self, job_id: str, notification_id: str) -> None:
        self.store.mark_notification_delivered(job_id, notification_id)

    def _tail(self, job_id: str, channel: str, limit: int) -> tuple[str, bool]:
        return self.store.tail(job_id, channel, limit)

    @staticmethod
    def _persist_completion_notification(manifest: dict[str, Any]) -> None:
        ShellJobStore.persist_completion_notification(manifest)

    @staticmethod
    def _read_json_optional(path: Path) -> dict[str, Any] | None:
        return ShellJobStore.read_json_optional(path)

    @staticmethod
    def _read_json_required(path: Path) -> dict[str, Any]:
        return ShellJobStore.read_json_required(path)

    @staticmethod
    def _write_json(path: Path, payload: dict[str, Any]) -> None:
        ShellJobStore.write_json(path, payload)

    def report_job_started(self, job_id: str, conduit: Any) -> None:
        """Report that one detached job is running, as a non-final update.

        The producer side of `RequestStage.UPDATE`. The requester's open request
        stays open -- the work has not finished, it has only begun -- and the agent
        records where its request stands without spending a model call on it, which
        is what `STATUS_UPDATE` means.

        Sent through the job runtime's *own* conduit, so the reporting runtime is
        the one that did the work. Failure here is not fatal: a missed start notice
        costs the agent a status line, while the close report is what actually
        resolves the request.
        """

        from aiix.orchestration.ports import build_package

        if conduit is None:
            return
        try:
            manifest = self.load_manifest(job_id)
        except ShellJobError:
            return
        signature = str(manifest.get("signature") or "")
        target = str(
            manifest.get("notification_target_runtime_id")
            or manifest.get("source_runtime_id")
            or ""
        )
        if not signature or not target:
            return
        response = RequestResponse(
            signature_id=signature,
            stage=RequestStage.UPDATE,
            reporter_signature_id=job_id,
            content={
                "text": (
                    "Shell job started: "
                    + json.dumps(
                        {
                            "event": "detached_shell_job_started",
                            "job_id": job_id,
                            "status": str(manifest.get("status") or "running"),
                            "command": str(manifest.get("command") or ""),
                        },
                        ensure_ascii=False,
                        sort_keys=True,
                    )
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
                info_id=f"info_job_started_{job_id.removeprefix('runtime_job_')}",
            )
        )

    def prepare_job_from_spec(self, job_id: str, spec: dict[str, Any]) -> None:
        """Write the durable manifest and spool for one package-delivered job.

        The equivalent of what `execute_shell` does inline before starting its
        monitor, but driven by a package instead of a method call. Everything the
        supervisor needs to be reattached after a restart is written here, because
        after this returns the job may outlive the process that started it.
        """

        session_id = str(spec.get("session_id") or "")
        source_runtime_id = str(spec.get("source_runtime_id") or "")
        command = str(spec.get("command") or "")
        if not session_id or not source_runtime_id or not command.strip():
            raise ShellJobError("Shell job spec is missing required correlation.")
        timestamp = utc_now_iso()
        manifest = {
            "schema_version": SHELL_JOB_SCHEMA_VERSION,
            "job_id": job_id,
            "runtime_id": job_id,
            "session_id": session_id,
            "source_runtime_id": source_runtime_id,
            "notification_target_runtime_id": str(
                spec.get("notification_target_runtime_id") or source_runtime_id
            ),
            "turn_signature": str(spec.get("turn_signature") or ""),
            "signature": str(spec.get("signature") or ""),
            "command": command,
            "working_directory": str(spec.get("working_directory") or ""),
            "detached": True,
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
            "max_runtime_seconds": spec.get("max_runtime_seconds"),
        }
        # `parent_runtime_id` means "the runtime this work reports to", not "whoever
        # called the constructor". Creation happens through the *tool* runtime's
        # conduit, but the requester waiting on this signature is the agent, and
        # startup reconciliation writes a lost-work notice into the parent's
        # transcript (`_close_orphaned_background_work`). Parented to the tool runtime
        # that notice would land where nothing reads it, and the agent would wait on a
        # request that can never close.
        self.runtime_registry.reparent(job_id, source_runtime_id)

        job_dir = self.store.job_dir(job_id)
        self.runtime_registry.artifact_guard.activate(job_dir)
        self.session_service.register_runtime(session_id, job_id)
        job_dir.mkdir(parents=False, exist_ok=False)
        (job_dir / "stdout.log").touch()
        (job_dir / "stderr.log").touch()
        self.store.write_manifest(manifest)

    def create_job_runtime(
        self,
        session_id: str,
        source_runtime_id: str,
    ) -> "RuntimeObject | None":
        """Mint one fresh job runtime, ready to be sent its work as a package.

        This is what `get_any_port("job")` resolves to. The runtime is created *before*
        the work is known — a job runtime carries exactly one job, so there is nothing
        to hand back and nothing to reuse. The command, working directory and limits
        arrive afterwards in a `ShellJobModule.PortDataType.START` package, which is
        what lets the Orchestrator own creation without knowing what a shell job is.
        """

        job_id = new_message_id("runtime_job")
        module = ShellJobModule(self, job_id, launch_new=True, detached=True)
        try:
            runtime = self.runtime_registry.create(
                runtime_kind="job",
                # Never a session: a job is not session-scoped (`D7`). The `session_id`
                # this factory receives is the *creator's*, which is the shared tool
                # runtime and has none anyway -- but relying on that would make the
                # record's shape depend on who happened to create it.
                session_id=None,
                runtime_id=job_id,
                parent_runtime_id=source_runtime_id,
                module=module,
                persistent=False,
                admission_timeout=None,
            )
        except RuntimeAdmissionError:
            return None
        runtime.set_inbox_pending_handler(self._drain_job_inbox)
        return runtime

    def _drain_job_inbox(self, runtime_id: str) -> None:
        """Start the single operation one job runtime exists to run, and answer asks.

        A job runtime takes one package of *work*. Anything queued behind it is
        returned without re-announcing the inbox, because re-announcing what cannot
        start would spin.

        A `ShellJobModule.PortDataType.QUERY` package is not work. It is a read of
        state this runtime already owns, so it is answered inline and never consumes
        the one operation slot —
        otherwise asking a running job how it is going could not be answered until it
        had finished, which is the opposite of the question.
        """

        from aiix.orchestration.ports import read_package

        runtime = self.runtime_registry.get(runtime_id)
        if runtime is None:
            return
        for instruction in runtime.drain_instructions():
            data_type, spec = read_package(instruction.payload)
            if data_type is ShellJobModule.PortDataType.QUERY:
                self._answer_job_query(runtime, runtime_id, spec)
                continue
            if (
                data_type is not None
                and data_type is not ShellJobModule.PortDataType.START
            ):
                raise NotImplementedError(
                    "Job runtime has no handler for port data type "
                    f"'{data_type.value}'."
                )
            if data_type is None:
                continue
            reports_to = str(spec.get("source_runtime_id") or "")
            job_session_id = str(spec.get("session_id") or "") or None
            # Bind the reporter *before* the work starts, not inside it. A runtime goes
            # to `running` the moment its operation begins, and a job carries no session
            # of its own (`D7`), so a lifecycle projection resolves its session through
            # its parent. Re-parenting later means the first update -- the one saying it
            # is running -- resolves to nobody and is silently not projected.
            self.runtime_registry.reparent(runtime_id, reports_to)
            started = runtime.start_operation(
                RuntimeOperationKey(
                    reports_to,
                    str(spec.get("signature") or instruction.signature),
                ),
                dict(spec),
                on_result=lambda _result, job=runtime_id: (
                    self._dispatch_job_completion(job)
                ),
                on_error=lambda _exc, job=runtime_id: (
                    self._dispatch_job_completion(job)
                ),
                thread_name=f"aiix-job-monitor-{runtime_id}",
                admission_timeout=None,
                session_id=job_session_id,
            )
            if not started:
                try:
                    runtime.queue_instruction(instruction, notify=False)
                except Exception:  # noqa: BLE001
                    pass
                return

    def _answer_job_query(
        self,
        runtime: Any,
        runtime_id: str,
        spec: dict[str, Any],
    ) -> None:
        """Answer one question about this job, back through the asker's port.

        The asker filed a request and is waiting on it, so the answer travels as an
        `update` carrying that signature — the same request/update path a job's own
        start report takes. Nothing reaches into anyone's object, and nothing polls a
        file on someone else's behalf: the runtime that owns the state reports it.

        Failure is reported the same way, because the asker is blocked either way. A
        query that cannot be answered and says nothing is a hang.
        """

        from aiix.orchestration.ports import build_package
        from aiix.runtime.runtime_request import RequestResponse, RequestStage

        signature_id = str(spec.get("signature_id") or spec.get("signature") or "")
        asker = str(spec.get("source_runtime_id") or "")
        conduit = getattr(runtime, "conduit", None)
        if not signature_id or not asker or conduit is None:
            return
        action = str(spec.get("action") or "status")
        try:
            payload = self._run_job_query(runtime_id, action, spec)
            content = {"ok": True, "output": payload}
        except Exception as exc:  # noqa: BLE001
            content = {"ok": False, "error": str(exc)}
        conduit.get_port(asker).send(
            build_package(
                StandbyToolModule.PortDataType.UPDATE,
                **RequestResponse(
                    signature_id=signature_id,
                    stage=RequestStage.CLOSE,
                    reporter_signature_id=runtime_id,
                    content=content,
                ).to_dict(),
            )
        )

    def _run_job_query(
        self,
        job_id: str,
        action: str,
        spec: dict[str, Any],
    ) -> dict[str, object]:
        """Read the state this job owns, for one query action."""

        session_id = str(spec.get("session_id") or "")
        if action == "status":
            return self.agent_status(job_id, session_id=session_id)
        if action == "wait":
            return self.wait_agent_status(
                job_id,
                session_id=session_id,
                wait_seconds=float(spec.get("wait_seconds") or 30.0),
            )
        if action == "read":
            return self.read(
                job_id,
                session_id=session_id,
                channel=str(spec.get("channel") or ""),
                offset=int(spec.get("offset") or 0),
                limit=int(spec.get("limit") or 32768),
            )
        if action == "cancel":
            return self.cancel(job_id, session_id=session_id)
        raise NotImplementedError(f"Job runtime has no query action '{action}'.")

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
        """Sort every stored job into revived, deliver-then-drop, or lost.

        Three outcomes, not two, and the middle one is easy to miss: a job that
        *finished* while aiix was not running is neither alive nor lost. It still owes
        its requester a close report, so its completion notice is persisted and its
        runtime record synced to terminated before it is dropped from consideration.

        The returned set is an exemption list handed to `reconcile_startup`, which
        would otherwise mark every nonterminal record from a prior process as lost.
        Only a revivable kind can appear in it, and only when its own durable state
        says the external work is genuinely still running.
        """

        if "job" not in REVIVABLE_RUNTIME_KINDS:
            # Revivability is declared in one place. If jobs stop being revivable,
            # this pass must not quietly keep reattaching them.
            return set()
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
                # One definition of "still alive", in the store, next to the durable
                # state it reads. Both halves are required: a live PID with a stale
                # heartbeat is a process that stopped doing the work.
                if self.store.supervisor_is_healthy(manifest):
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
                # A job carries no session (`D7`); the work it runs carries one, and
                # the operation is attributed with it below. Creating it *with* a
                # session collides on restart, because the record it is reattaching to
                # was written without one.
                session_id=None,
                runtime_id=job_id,
                parent_runtime_id=source_runtime_id,
                signature=signature,
                module=module,
                persistent=False,
                admission_timeout=None,
            )
            # Every job runtime drains its own inbox. Only the factory path used to
            # install this, which was invisible while nothing addressed a job after
            # creation -- a reattached or foreground-started job accepted packages and
            # never looked at them, so the sender was told `accepted` and waited on an
            # answer that could not come.
            runtime.set_inbox_pending_handler(self._drain_job_inbox)
            admission = runtime.start_operation(
                RuntimeOperationKey(source_runtime_id, signature),
                None,
                session_id=session_id,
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

    def _start_job_through_port(
        self,
        *,
        conduit: Any,
        context: ToolExecutionContext,
        session_id: str,
        source_runtime_id: str,
        notification_target_runtime_id: str,
        command: str,
        cwd: Path,
        max_runtime_seconds: float | None,
    ) -> ToolResult:
        """Start one detached job by creating its runtime and sending it the work.

        Two steps, deliberately separate. Creation is explicit because a job runtime
        carries exactly one job, so there is nothing to share and asking for "any" of
        them would hand this work to a runtime already running something else. The
        identity that comes back is then addressed with `get_port`, which resolves
        rather than creates — so every later reference to this job is free.

        Anything that fails after creation cancels the runtime by the id we were
        given. That is the whole reason creation is named rather than implicit: there
        is no anonymous runtime left behind to discover later.
        """

        from aiix.orchestration.ports import PORT_ACCEPTED, build_package

        job_id = conduit.create_runtime("job")
        if not job_id:
            return ToolResult(
                tool_name="shell_command",
                success=False,
                error="No job runtime could be created.",
            )
        runtime = self.runtime_registry.get(job_id)
        if runtime is None:
            return ToolResult(
                tool_name="shell_command",
                success=False,
                error="The created job runtime is unavailable.",
            )
        outcome = conduit.get_port(job_id).send(
            build_package(
                ShellJobModule.PortDataType.START,
                signature=context.signature,
                session_id=session_id,
                source_runtime_id=source_runtime_id,
                notification_target_runtime_id=notification_target_runtime_id,
                turn_signature=context.turn_signature or "",
                command=command,
                working_directory=str(cwd),
                max_runtime_seconds=max_runtime_seconds,
            )
        )
        if outcome != PORT_ACCEPTED:
            self.runtime_registry.cancel_runtime(job_id, f"shell job {outcome}")
            return ToolResult(
                tool_name="shell_command",
                success=False,
                error=f"Shell job was not accepted: {outcome}",
            )
        module = runtime.module
        launched = isinstance(module, ShellJobModule) and module.launched.wait(
            timeout=10.0
        )
        if not launched or getattr(module, "launch_error", None):
            error = (
                getattr(module, "launch_error", None)
                or "Shell job supervisor could not start."
            )
            self.runtime_registry.cancel_runtime(job_id, error)
            return ToolResult(tool_name="shell_command", success=False, error=error)
        return ToolResult(
            tool_name="shell_command",
            success=True,
            output=_agent_job_status(self.status(job_id, session_id=session_id)),
            yield_after_append=True,
        )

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
        # A detached job gets a runtime of its own, reached through the conduit.
        # Foreground stays here in the standby tool runtime: the two are peers, one
        # serving many calls and one carrying a single background job.
        if detached:
            # A detached job needs a runtime of its own, and only the Orchestrator
            # creates runtimes. Without a conduit there is no way to ask for one, and
            # no fallback: creating it here would be exactly the direct construction
            # that G5/G6 removed.
            if context.conduit is None:
                return ToolResult(
                    tool_name="shell_command",
                    success=False,
                    error=(
                        "A detached shell job requires a port conduit; this "
                        "composition cannot create runtimes."
                    ),
                )
            return self._start_job_through_port(
                conduit=context.conduit,
                context=context,
                session_id=session_id,
                source_runtime_id=source_runtime_id,
                notification_target_runtime_id=notification_target_runtime_id,
                command=command,
                cwd=cwd,
                max_runtime_seconds=max_runtime_seconds,
            )

        # Foreground only from here: it runs inside the standby tool runtime that
        # called the tool, and the caller blocks on its result.
        job_id = new_message_id("runtime_job")
        module = ShellJobModule(
            self,
            job_id,
            launch_new=True,
            detached=False,
            emit_stream=context.emit_stream,
        )
        try:
            runtime = self.runtime_registry.create(
                runtime_kind="job",
                # A job carries no session (`D7`); the work it runs carries one, and
                # the operation is attributed with it below. Creating it *with* a
                # session collides on restart, because the record it is reattaching to
                # was written without one.
                session_id=None,
                runtime_id=job_id,
                parent_runtime_id=source_runtime_id,
                signature=context.signature,
                module=module,
                persistent=False,
                admission_timeout=None,
            )
            # Every job runtime drains its own inbox. Only the factory path used to
            # install this, which was invisible while nothing addressed a job after
            # creation -- a reattached or foreground-started job accepted packages and
            # never looked at them, so the sender was told `accepted` and waited on an
            # answer that could not come.
            runtime.set_inbox_pending_handler(self._drain_job_inbox)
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
            # Always false here: the detached path never reaches this manifest, it
            # writes its own in `prepare_job_from_spec`.
            "detached": False,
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
        # No completion dispatch here: a foreground caller is blocked on the result
        # and receives it directly. Reporting is the job runtime's concern, and a job
        # runtime only exists for the detached path.
        def monitor_completed(_result: object) -> None:
            finished.set()

        def monitor_failed(exc: BaseException) -> None:
            runtime_error.append(str(exc))
            finished.set()

        started = runtime.start_operation(
            RuntimeOperationKey(source_runtime_id, context.signature),
            None,
            on_result=monitor_completed,
            on_error=monitor_failed,
            thread_name=f"aiix-job-monitor-{job_id}",
            admission_timeout=None,
            session_id=session_id,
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
    """Return whether a process with this PID is running. See `shell_job_store`.

    Delegates because the Windows answer is subtle: `os.kill(pid, 0)` sends a real
    Ctrl+C there rather than probing, and this is called on supervisors we are trying
    to keep alive.
    """

    return process_exists(pid)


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
