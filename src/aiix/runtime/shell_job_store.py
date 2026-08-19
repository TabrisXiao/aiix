"""Durable state for shell jobs: manifests, job directories, and their transitions.

This is storage, not a service. Nothing holds it to *do* work — a job runtime reads
and writes its own manifest through it, and startup recovery reads every manifest
through it to decide which runtimes should exist.

It exists separately from the job runtime because durable job state has to outlive
any single runtime object. A detached job's supervisor is a real OS process that
survives the aiix process that started it; on the next start there is no runtime yet,
and the only record of what was running is here. The runtime list says *what* to
revive, and this says *how*: the command, the working directory, the supervisor PID,
and the heartbeat that decides whether that process is still alive.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from aiix.domain.models import RuntimeRecord
from aiix.domain.protocol import utc_now_iso
from aiix.storage.base import RuntimeRepository

SHELL_JOB_SCHEMA_VERSION = 1
SHELL_JOB_TERMINAL_STATUSES = {"succeeded", "failed", "cancelled", "lost"}

_JOB_ID = re.compile(r"^runtime_job_[A-Za-z0-9_-]+$")


class ShellJobError(RuntimeError):
    """Report a durable job validation or execution failure."""


def runtime_status_for_job(job_status: str) -> str:
    """Project a job-manifest status onto the runtime status vocabulary.

    Job status says how the *work* turned out; runtime status says what became of the
    runtime that ran it. Everything that finished — however it finished — leaves a
    terminated runtime. Only `lost` crosses over unchanged, because that is exactly
    what it means on both sides: nobody can say what happened.
    """

    return "lost" if job_status == "lost" else "terminated"


class ShellJobStore:
    """Own the durable spool one shell job leaves on disk."""

    def __init__(
        self,
        temp_root: Path,
        runtime_repository: RuntimeRepository,
        *,
        heartbeat_interval_seconds: float = 1.0,
        stale_after_seconds: float = 10.0,
        result_tail_bytes: int = 32768,
    ) -> None:
        """Create the spool root and bind the durable runtime record store."""

        self.jobs_root = (temp_root / "jobs").resolve()
        self.jobs_root.mkdir(parents=True, exist_ok=True)
        self.runtime_repository = runtime_repository
        self.heartbeat_interval_seconds = max(0.25, heartbeat_interval_seconds)
        # Never call a job stale before it has had a chance to beat twice. A tighter
        # window would declare healthy supervisors lost on a slow machine.
        self.stale_after_seconds = max(
            self.heartbeat_interval_seconds * 2,
            stale_after_seconds,
        )
        self.result_tail_bytes = max(1024, result_tail_bytes)
        self._notification_lock = threading.RLock()

    # -- Layout -----------------------------------------------------------------

    def job_dir(self, job_id: str) -> Path:
        """Return one job's directory, refusing any id that escapes the spool."""

        if not _JOB_ID.fullmatch(job_id):
            raise ShellJobError("Invalid shell job ID.")
        path = (self.jobs_root / job_id).resolve()
        if path.parent != self.jobs_root:
            raise ShellJobError("Shell job path escapes the jobs root.")
        return path

    def iter_manifest_paths(self) -> Iterator[Path]:
        """Yield every stored manifest path in stable order."""

        return iter(sorted(self.jobs_root.glob("*/job.json")))

    # -- Manifests --------------------------------------------------------------

    def load_manifest(self, job_id: str) -> dict[str, Any]:
        """Return one validated manifest by job id."""

        return self.read_manifest_path(self.job_dir(job_id) / "job.json")

    def read_manifest_path(self, path: Path) -> dict[str, Any]:
        """Return one validated manifest, refusing anything outside the spool."""

        resolved = path.resolve()
        if resolved.parent.parent != self.jobs_root:
            raise ShellJobError("Shell job path escapes the jobs root.")
        payload = self.read_json_required(resolved)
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

    def write_manifest(self, manifest: dict[str, Any]) -> None:
        """Persist one manifest to its own job directory."""

        self.write_json(
            self.job_dir(str(manifest["job_id"])) / "job.json",
            manifest,
        )

    def require_session_job(self, job_id: str, session_id: str) -> dict[str, Any]:
        """Return a manifest only when it belongs to the asking session."""

        manifest = self.load_manifest(job_id)
        if str(manifest["session_id"]) != session_id:
            raise ShellJobError("Shell job does not belong to the active session.")
        return manifest

    # -- Transitions ------------------------------------------------------------

    def mark_lost(self, manifest: dict[str, Any], error: str) -> None:
        """Record that nobody can say how this job ended."""

        timestamp = utc_now_iso()
        manifest.update(
            {
                "status": "lost",
                "error": error,
                "finished_at": timestamp,
                "updated_at": timestamp,
            }
        )
        self.persist_completion_notification(manifest)
        self.write_manifest(manifest)

    def mark_cancelled(self, manifest: dict[str, Any], error: str) -> None:
        """Record a cancelled job and the result its supervisor never wrote."""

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
        self.persist_completion_notification(manifest)
        job_dir = self.job_dir(job_id)
        self.write_json(job_dir / "job.json", manifest)
        self.write_json(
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

    def sync_terminal_runtime(self, manifest: dict[str, Any]) -> None:
        """Bring the durable runtime record in line with a finished manifest."""

        runtime_id = str(manifest["runtime_id"])
        status = runtime_status_for_job(str(manifest["status"]))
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

    # -- Completion notices -----------------------------------------------------

    @staticmethod
    def persist_completion_notification(manifest: dict[str, Any]) -> None:
        """Add a durable pending notice only for accepted detached jobs.

        A foreground job answers its caller directly, so it needs no notice. A
        detached one may finish while nothing is listening — including while aiix is
        not running — so the obligation to report is written down.
        """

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

    def mark_notification_delivered(self, job_id: str, notification_id: str) -> None:
        """Durably retire one notification so a restart never replays it.

        Submission happens before this write. If the process stops in between, the
        notification stays `pending` and is re-submitted on the next start; the
        deterministic `info_id` keeps the session's persistence idempotent, so the
        transcript never gains a duplicate.
        """

        with self._notification_lock:
            try:
                path = self.job_dir(job_id) / "job.json"
                current = self.read_manifest_path(path)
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
            self.write_json(path, current)

    # -- Liveness ---------------------------------------------------------------

    def supervisor_is_healthy(self, manifest: dict[str, Any]) -> bool:
        """Return whether this job's supervisor process is still genuinely alive.

        Both halves are required. A live PID with a stale heartbeat is a process that
        stopped doing the work, and a fresh heartbeat from a dead PID cannot happen.
        This is the check that decides whether a job is reattached at startup or
        declared lost, which is why it reads only durable state.
        """

        supervisor_pid = positive_int(manifest.get("supervisor_pid"))
        heartbeat = parse_timestamp(manifest.get("heartbeat_at"))
        if supervisor_pid is None or heartbeat is None:
            return False
        if not process_exists(supervisor_pid):
            return False
        age = (datetime.now(timezone.utc) - heartbeat).total_seconds()
        return age <= self.stale_after_seconds

    # -- Output -----------------------------------------------------------------

    def tail(self, job_id: str, channel: str, limit: int) -> tuple[str, bool]:
        """Return the last `limit` bytes of one channel and whether it was clipped."""

        path = self.job_dir(job_id) / f"{channel}.log"
        size = path.stat().st_size
        with path.open("rb") as handle:
            handle.seek(max(0, size - limit))
            data = handle.read(limit)
        return data.decode("utf-8", errors="replace"), size > limit

    # -- JSON -------------------------------------------------------------------

    @staticmethod
    def read_json_optional(path: Path) -> dict[str, Any] | None:
        """Return one JSON object, or None if it is absent or unreadable."""

        try:
            with path.open("r", encoding="utf-8") as handle:
                payload = json.load(handle)
        except (OSError, json.JSONDecodeError):
            return None
        return payload if isinstance(payload, dict) else None

    @staticmethod
    def read_json_required(path: Path) -> dict[str, Any]:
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
            raise ShellJobError(
                f"Shell job manifest was not found: {job_id}"
            ) from last_error
        detail = str(last_error) if last_error is not None else "unknown read failure"
        raise ShellJobError(
            f"Shell job manifest could not be read: {job_id}: {detail}"
        ) from last_error

    @staticmethod
    def write_json(path: Path, payload: dict[str, Any]) -> None:
        """Write one JSON object atomically, so no reader ever sees a partial file."""

        temporary = path.with_name(
            f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp"
        )
        with temporary.open("w", encoding="utf-8", newline="\n") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        replace_with_retry(temporary, path)


def parse_timestamp(value: object) -> datetime | None:
    """Return one ISO timestamp as an aware datetime, or None if it is not one."""

    if not isinstance(value, str) or not value:
        return None
    try:
        # `fromisoformat` rejects a trailing `Z` on older Pythons; normalize it.
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)


def positive_int(value: object) -> int | None:
    """Return a strictly positive int, or None for anything else."""

    try:
        number = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def process_exists(pid: int) -> bool:
    """Return whether a process with this PID is currently running.

    **Do not use `os.kill(pid, 0)` here on Windows.** `signal.CTRL_C_EVENT` is `0`, so
    CPython routes that call to `GenerateConsoleCtrlEvent(CTRL_C_EVENT, pid)` — it
    delivers a real Ctrl+C rather than probing anything. Supervisors are spawned with
    `CREATE_NEW_PROCESS_GROUP`, which makes their PID a valid process-group id, so the
    event reaches them; nothing dies today only because Windows disables Ctrl+C for
    groups created that way. Against a target sharing our console the event comes back
    to us instead, raising `KeyboardInterrupt` in aiix itself.

    `OpenProcess` with `PROCESS_QUERY_LIMITED_INFORMATION` asks the question that was
    actually meant, and delivers nothing.
    """

    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return False
        try:
            # A handle still opens for a process that exited but has not been
            # reaped, so confirm it is not already signalled.
            still_running = kernel32.WaitForSingleObject(handle, 0) != 0  # WAIT_OBJECT_0
        finally:
            kernel32.CloseHandle(handle)
        return still_running
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        # It exists; we simply may not signal it.
        return True
    return True


def replace_with_retry(source: Path, target: Path) -> None:
    """Replace one file, tolerating the brief sharing denials Windows can raise."""

    for attempt in range(20):
        try:
            os.replace(source, target)
            return
        except PermissionError:
            if attempt == 19:
                raise
            time.sleep(0.02)
