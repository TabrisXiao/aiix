"""Durable shell-job manifests, spools, and state transitions.

Jobs are managed work owned by the shared ``ShellExecutionRuntime``; they are not
runtime objects. Their signature is both request correlation and durable identity.
The store outlives the in-process manager so detached supervisors can be recovered.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator

from aiix.domain.protocol import utc_now_iso

SHELL_JOB_SCHEMA_VERSION = 2
SHELL_JOB_TERMINAL_STATUSES = {"succeeded", "failed", "cancelled", "lost"}

_SIGNATURE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,191}$")


class ShellJobError(RuntimeError):
    """Report a durable job validation or execution failure."""


class ShellJobStore:
    """Own the durable spool one signature-keyed shell job leaves on disk."""

    def __init__(
        self,
        artifact_root_for_session: Callable[[str | None], Path],
        iter_artifact_roots: Callable[[], Iterable[Path]],
        *,
        monitor_dir: Path,
        heartbeat_interval_seconds: float = 1.0,
        stale_after_seconds: float = 10.0,
        result_tail_bytes: int = 32768,
    ) -> None:
        """Create the spool root and configure durable liveness checks."""

        self._artifact_root_for_session = artifact_root_for_session
        self._iter_artifact_roots = iter_artifact_roots
        self._monitor_dir = monitor_dir
        self._entry_lock = threading.RLock()
        self._job_paths: dict[str, Path] = {}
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

    def job_dir(self, signature: str, session_id: str | None = None) -> Path:
        """Return one job directory, refusing unsafe signatures."""

        if not _SIGNATURE.fullmatch(signature):
            raise ShellJobError("Invalid shell job signature.")
        if session_id:
            root = self._artifact_root_for_session(session_id).resolve()
            root.mkdir(parents=True, exist_ok=True)
            path = (root / signature).resolve()
            if path.parent != root:
                raise ShellJobError("Shell job path escapes the session temp root.")
            self._job_paths[signature] = path
            return path
        known = self._job_paths.get(signature)
        if known is not None:
            return known
        for manifest_path in self.iter_manifest_paths():
            if manifest_path.parent.name == signature:
                self._job_paths[signature] = manifest_path.parent.resolve()
                return self._job_paths[signature]
        raise ShellJobError(f"Shell job manifest was not found: {signature}")

    def _is_direct_artifact(self, path: Path) -> bool:
        """Return whether a path is directly beneath a registered temp root."""

        resolved = path.resolve()
        return any(
            resolved.parent == root.resolve()
            for root in self._iter_artifact_roots()
        )

    def register_job(self, signature: str, session_id: str) -> Path:
        """Bind a new signature to its session-owned flat temp directory."""

        path = self.job_dir(signature, session_id)
        if not self._is_direct_artifact(path):
            raise ShellJobError("Shell job path escapes the jobs root.")
        return path

    def iter_manifest_paths(self) -> Iterator[Path]:
        """Yield every stored manifest path in stable order."""

        paths: list[Path] = []
        for root in self._iter_artifact_roots():
            resolved = root.resolve()
            if not resolved.exists():
                continue
            paths.extend(resolved.glob("*/manifest.json"))
        return iter(sorted(paths))

    # -- Manifests --------------------------------------------------------------

    def load_manifest(self, signature: str) -> dict[str, Any]:
        """Return one validated manifest by signature."""

        return self.read_manifest_path(self.job_dir(signature) / "manifest.json")

    def read_manifest_path(self, path: Path) -> dict[str, Any]:
        """Return one validated manifest, refusing anything outside the spool."""

        resolved = path.resolve()
        if not self._is_direct_artifact(resolved.parent):
            raise ShellJobError("Shell job path escapes the jobs root.")
        return self._validated(self.read_json_required(resolved), resolved.parent)

    def _validated(self, payload: dict[str, Any], job_dir: Path) -> dict[str, Any]:
        """Validate one manifest read from `job_dir` and remember where it lives."""

        if int(payload.get("schema_version", 0)) != SHELL_JOB_SCHEMA_VERSION:
            raise ShellJobError("Unsupported shell job schema version.")
        signature = str(payload.get("signature", ""))
        if not _SIGNATURE.fullmatch(signature) or job_dir.name != signature:
            raise ShellJobError("Invalid shell job signature identity.")
        if str(payload.get("kind")) != "shell_job":
            raise ShellJobError("Artifact is not a shell job.")
        self._job_paths[signature] = job_dir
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
            self.job_dir(str(manifest["signature"])) / "manifest.json",
            manifest,
        )
        self.settle_entry(manifest)

    def require_session_job(self, signature: str, session_id: str) -> dict[str, Any]:
        """Return a manifest only when it belongs to the asking session."""

        manifest = self.load_manifest(signature)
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
        signature = str(manifest["signature"])
        manifest.update(
            {
                "status": "cancelled",
                "error": error,
                "finished_at": timestamp,
                "updated_at": timestamp,
            }
        )
        self.persist_completion_notification(manifest)
        job_dir = self.job_dir(signature)
        self.write_json(job_dir / "manifest.json", manifest)
        self.write_json(
            job_dir / "result.json",
            {
                "signature": signature,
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
        signature = str(manifest["signature"])
        manifest["notification"] = {
            "notification_id": f"info_job_completion_{signature.removeprefix('sig_')}",
            "state": "pending",
            "target_runtime_id": str(
                manifest.get("notification_target_runtime_id")
                or manifest["source_runtime_id"]
            ),
            "created_at": str(manifest.get("finished_at") or utc_now_iso()),
            "delivered_at": None,
        }

    def mark_notification_delivered(self, signature: str, notification_id: str) -> None:
        """Durably retire one notification so a restart never replays it.

        Submission happens before this write. If the process stops in between, the
        notification stays `pending` and is re-submitted on the next start; the
        deterministic `info_id` keeps the session's persistence idempotent, so the
        transcript never gains a duplicate.
        """

        with self._notification_lock:
            try:
                path = self.job_dir(signature) / "manifest.json"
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
            self.settle_entry(current)

    # -- Monitor list -----------------------------------------------------------
    #
    # One small entry per job AIIX still owes something: `open` while the job is
    # unfinished, `awaiting_delivery` once it finished but its detached completion
    # notice has not reached its agent. Startup reads only these entries, so its
    # cost follows the open jobs rather than every spool ever written. Only AIIX
    # writes them, never a supervisor: an entry means "AIIX must still act".

    def _entry_path(self, signature: str) -> Path:
        if not _SIGNATURE.fullmatch(signature):
            raise ShellJobError("Invalid shell job signature.")
        return self._monitor_dir / f"job.{signature}.json"

    def entries(self) -> list[dict[str, Any]]:
        """Return every job entry in the monitor list, in a stable order."""

        if not self._monitor_dir.is_dir():
            return []
        entries: list[dict[str, Any]] = []
        for path in sorted(self._monitor_dir.glob("job.*.json")):
            signature = path.name[len("job.") : -len(".json")]
            payload = self.read_json_optional(path)
            if (
                payload is not None
                and _SIGNATURE.fullmatch(signature)
                and str(payload.get("signature")) == signature
            ):
                entries.append(payload)
        return entries

    def open_entry(self, signature: str, session_id: str, *, detached: bool) -> None:
        """List a job as open before its spool or supervisor exists."""

        with self._entry_lock:
            self._monitor_dir.mkdir(parents=True, exist_ok=True)
            self.write_json(
                self._entry_path(signature),
                {
                    "signature": signature,
                    "session_id": session_id,
                    "detached": detached,
                    "state": "open",
                    "owner_pid": os.getpid(),
                    "finished_at": None,
                },
            )

    def remove_entry(self, signature: str) -> None:
        """Drop one job from the monitor list."""

        with self._entry_lock:
            self._entry_path(signature).unlink(missing_ok=True)

    def settle_entry(
        self,
        manifest: dict[str, Any],
        *,
        owner_pid: int | None = None,
    ) -> None:
        """Make one job's entry match its manifest; write only on a change.

        Unfinished: `open`. Finished with a pending detached notice:
        `awaiting_delivery`. Anything else is owed nothing and leaves the list.
        `owner_pid` defaults to this process for an unfinished job, which only the
        process that runs or reattached it writes.
        """

        signature = str(manifest["signature"])
        status = str(manifest.get("status"))
        notification = manifest.get("notification")
        if status not in SHELL_JOB_TERMINAL_STATUSES:
            state = "open"
        elif (
            bool(manifest.get("detached"))
            and isinstance(notification, dict)
            and notification.get("state") == "pending"
        ):
            state = "awaiting_delivery"
        else:
            self.remove_entry(signature)
            return
        desired = {
            "signature": signature,
            "session_id": str(manifest.get("session_id") or ""),
            "detached": bool(manifest.get("detached")),
            "state": state,
            "owner_pid": os.getpid() if owner_pid is None else owner_pid,
            "finished_at": manifest.get("finished_at"),
        }
        with self._entry_lock:
            path = self._entry_path(signature)
            if self.read_json_optional(path) == desired:
                return
            self._monitor_dir.mkdir(parents=True, exist_ok=True)
            self.write_json(path, desired)

    def seed_entries_once(self) -> None:
        """Build entries from every stored spool once, for jobs made before them.

        This is the only full scan of the spools, and it runs on the first start
        with a monitor list. Their owner is unknown, so it is recorded as 0.
        """

        marker = self._monitor_dir / ".seeded.job"
        if marker.exists():
            return
        listed = {str(entry["signature"]) for entry in self.entries()}
        for path in self.iter_manifest_paths():
            # An existing entry is newer knowledge than the spool scan.
            if path.parent.name in listed:
                continue
            try:
                self.settle_entry(self.read_manifest_path(path), owner_pid=0)
            except (ShellJobError, TypeError, ValueError):
                continue
        self._monitor_dir.mkdir(parents=True, exist_ok=True)
        marker.write_text("1", encoding="utf-8")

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

    def tail(self, signature: str, channel: str, limit: int) -> tuple[str, bool]:
        """Return the last `limit` bytes of one channel and whether it was clipped."""

        path = self.job_dir(signature) / f"{channel}.log"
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

        signature = path.parent.name
        if not saw_existing_file and isinstance(last_error, FileNotFoundError):
            raise ShellJobError(
                f"Shell job manifest was not found: {signature}"
            ) from last_error
        detail = str(last_error) if last_error is not None else "unknown read failure"
        raise ShellJobError(
            f"Shell job manifest could not be read: {signature}: {detail}"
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
