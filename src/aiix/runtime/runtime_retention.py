"""Safe retention and disk-quota enforcement for runtime lifecycle artifacts."""

from __future__ import annotations

import json
import shutil
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

from aiix.domain.models import RuntimeRecord
from aiix.storage.base import RuntimeRepository

# Two distinct vocabularies. A runtime status describes the runtime; a job manifest
# status describes the work. They were aliased while both used the same words, but a
# runtime no longer carries a work outcome — see refactor.md G4.
_TERMINAL_STATUSES = {"terminated", "lost"}
_JOB_TERMINAL_STATUSES = {"succeeded", "failed", "cancelled", "lost"}


@dataclass(slots=True, frozen=True)
class RuntimeRetentionPolicy:
    """Configure terminal-record retention and reserved-temp disk quotas."""

    cleanup_interval_seconds: float = 300.0
    terminal_record_max_age_days: float | None = 90.0
    terminal_records_per_session: int | None = 1000
    terminal_records_global: int | None = 10000
    operation_artifact_max_age_days: float | None = 14.0
    operation_artifact_max_bytes: int | None = 512 * 1024 * 1024
    job_artifact_max_age_days: float | None = 30.0
    job_artifact_max_bytes: int | None = 2 * 1024 * 1024 * 1024

    @classmethod
    def from_dict(cls, values: dict[str, object] | None) -> "RuntimeRetentionPolicy":
        """Load nonnegative optional limits; null disables an individual limit."""

        defaults = cls()
        raw = values or {}

        def positive_float(name: str) -> float:
            fallback = float(getattr(defaults, name))
            try:
                value = float(raw.get(name, fallback))
            except (TypeError, ValueError):
                return fallback
            return value if value > 0 else fallback

        def optional_float(name: str) -> float | None:
            value = raw.get(name, getattr(defaults, name))
            if value is None:
                return None
            try:
                parsed = float(value)
            except (TypeError, ValueError):
                return getattr(defaults, name)
            return parsed if parsed >= 0 else getattr(defaults, name)

        def optional_int(name: str) -> int | None:
            value = raw.get(name, getattr(defaults, name))
            if value is None:
                return None
            try:
                parsed = int(value)
            except (TypeError, ValueError):
                return getattr(defaults, name)
            return parsed if parsed >= 0 else getattr(defaults, name)

        return cls(
            cleanup_interval_seconds=positive_float("cleanup_interval_seconds"),
            terminal_record_max_age_days=optional_float(
                "terminal_record_max_age_days"
            ),
            terminal_records_per_session=optional_int(
                "terminal_records_per_session"
            ),
            terminal_records_global=optional_int("terminal_records_global"),
            operation_artifact_max_age_days=optional_float(
                "operation_artifact_max_age_days"
            ),
            operation_artifact_max_bytes=optional_int(
                "operation_artifact_max_bytes"
            ),
            job_artifact_max_age_days=optional_float(
                "job_artifact_max_age_days"
            ),
            job_artifact_max_bytes=optional_int("job_artifact_max_bytes"),
        )


@dataclass(slots=True, frozen=True)
class RuntimeRetentionReport:
    """Summarize one best-effort cleanup pass."""

    completed_at: str
    deleted_runtime_records: int = 0
    deleted_operation_artifacts: int = 0
    deleted_job_artifacts: int = 0
    reclaimed_bytes: int = 0
    remaining_operation_bytes: int = 0
    remaining_job_bytes: int = 0
    quota_shortfall_bytes: int = 0
    errors: tuple[str, ...] = ()


class RuntimeArtifactGuard:
    """Serialize operation activation against retention deletion."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._active: set[Path] = set()

    def activate(self, path: Path) -> None:
        """Protect a resolved operation directory before it is created or reused."""

        with self._lock:
            self._active.add(path.resolve())

    def deactivate(self, path: Path) -> None:
        """Stop protecting one completed operation directory."""

        with self._lock:
            self._active.discard(path.resolve())

    def snapshot(self) -> set[Path]:
        """Return active paths for reporting and initial candidate filtering."""

        with self._lock:
            return set(self._active)

    def delete_if_inactive(
        self,
        path: Path,
        root: Path,
        errors: list[str],
    ) -> bool:
        """Recheck protection and delete under the same guard lock."""

        with self._lock:
            resolved = path.resolve()
            if resolved in self._active:
                return False
            return _delete_reserved_dir(resolved, root, errors)


@dataclass(slots=True, frozen=True)
class _ArtifactCandidate:
    path: Path
    updated_at: datetime
    size: int
    eligible: bool


class RuntimeRetentionManager:
    """Prune only terminal records and unprotected reserved-temp artifacts."""

    def __init__(
        self,
        repository: RuntimeRepository,
        temp_root: Path,
        policy: RuntimeRetentionPolicy | None = None,
        *,
        protected_runtime_ids: Callable[[], set[str]] | None = None,
        protected_artifact_paths: Callable[[], set[Path]] | None = None,
        artifact_guard: RuntimeArtifactGuard | None = None,
    ) -> None:
        self._repository = repository
        self._temp_root = temp_root.resolve()
        self.policy = policy or RuntimeRetentionPolicy()
        self._protected_runtime_ids = protected_runtime_ids or set
        self._protected_artifact_paths = protected_artifact_paths or set
        self._artifact_guard = artifact_guard or RuntimeArtifactGuard()
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread: threading.Thread | None = None
        self._last_report = RuntimeRetentionReport(completed_at=_now_iso())

    @property
    def last_report(self) -> RuntimeRetentionReport:
        """Return the latest immutable cleanup report."""

        with self._lock:
            return self._last_report

    def start(self) -> None:
        """Start one periodic janitor thread if it is not already alive."""

        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop.clear()
            self._wake.clear()
            self._thread = threading.Thread(
                target=self._run,
                name="aiix-runtime-retention",
                daemon=True,
            )
            self._thread.start()

    def stop(self) -> None:
        """Stop periodic cleanup before application runtime shutdown."""

        with self._lock:
            thread = self._thread
            self._stop.set()
            self._wake.set()
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=5.0)
        with self._lock:
            self._thread = None

    def request_cleanup(self) -> None:
        """Wake the janitor without running filesystem work on the caller."""

        self._wake.set()

    def cleanup(self) -> RuntimeRetentionReport:
        """Run one synchronous, best-effort cleanup pass."""

        errors: list[str] = []
        protected_ids = set(self._protected_runtime_ids())
        protected_ids.update(self._pending_notification_runtime_ids())
        protected_paths = {
            path.resolve() for path in self._protected_artifact_paths()
        } | self._artifact_guard.snapshot()
        deleted_records = self._prune_records(protected_ids, errors)
        operation_result = self._prune_artifact_root(
            self._temp_root / "operations",
            max_age_days=self.policy.operation_artifact_max_age_days,
            max_bytes=self.policy.operation_artifact_max_bytes,
            protected_paths=protected_paths,
            job_artifacts=False,
            errors=errors,
        )
        job_result = self._prune_artifact_root(
            self._temp_root / "jobs",
            max_age_days=self.policy.job_artifact_max_age_days,
            max_bytes=self.policy.job_artifact_max_bytes,
            protected_paths=protected_paths,
            job_artifacts=True,
            errors=errors,
        )
        operation_count, operation_reclaimed, operation_remaining, operation_shortfall = (
            operation_result
        )
        job_count, job_reclaimed, job_remaining, job_shortfall = job_result
        report = RuntimeRetentionReport(
            completed_at=_now_iso(),
            deleted_runtime_records=deleted_records,
            deleted_operation_artifacts=operation_count,
            deleted_job_artifacts=job_count,
            reclaimed_bytes=operation_reclaimed + job_reclaimed,
            remaining_operation_bytes=operation_remaining,
            remaining_job_bytes=job_remaining,
            quota_shortfall_bytes=operation_shortfall + job_shortfall,
            errors=tuple(errors),
        )
        with self._lock:
            self._last_report = report
        return report

    def _pending_notification_runtime_ids(self) -> set[str]:
        """Protect records whose detached completion has not reached an agent."""

        protected: set[str] = set()
        jobs_root = self._temp_root / "jobs"
        if not jobs_root.exists():
            return protected
        for manifest_path in jobs_root.glob("*/job.json"):
            manifest = _read_json(manifest_path)
            notification = manifest.get("notification") if manifest is not None else None
            runtime_id = manifest.get("runtime_id") if manifest is not None else None
            if (
                isinstance(notification, dict)
                and notification.get("state") == "pending"
                and isinstance(runtime_id, str)
                and runtime_id
            ):
                protected.add(runtime_id)
        return protected

    def _run(self) -> None:
        """Clean immediately, then on interval or explicit wakeups."""

        while not self._stop.is_set():
            try:
                self.cleanup()
            except Exception as exc:  # noqa: BLE001
                with self._lock:
                    self._last_report = RuntimeRetentionReport(
                        completed_at=_now_iso(),
                        errors=(str(exc),),
                    )
            self._wake.wait(timeout=self.policy.cleanup_interval_seconds)
            self._wake.clear()

    def _prune_records(self, protected: set[str], errors: list[str]) -> int:
        """Delete expired/excess terminal records, oldest first."""

        try:
            records = self._repository.list_all()
        except Exception as exc:  # noqa: BLE001
            errors.append(f"runtime record scan failed: {exc}")
            return 0
        terminal = [
            record
            for record in records
            if record.status in _TERMINAL_STATUSES
            and record.runtime_id not in protected
        ]
        terminal.sort(key=_record_time)
        delete_ids: set[str] = set()
        if self.policy.terminal_record_max_age_days is not None:
            cutoff = _now() - timedelta(
                days=self.policy.terminal_record_max_age_days
            )
            delete_ids.update(
                record.runtime_id
                for record in terminal
                if _record_time(record) < cutoff
            )
        per_session = self.policy.terminal_records_per_session
        if per_session is not None:
            sessions: dict[str, list[RuntimeRecord]] = {}
            for record in terminal:
                if record.runtime_id not in delete_ids:
                    sessions.setdefault(record.session_id, []).append(record)
            for session_records in sessions.values():
                excess = max(0, len(session_records) - per_session)
                delete_ids.update(
                    record.runtime_id for record in session_records[:excess]
                )
        global_limit = self.policy.terminal_records_global
        if global_limit is not None:
            remaining = [
                record for record in terminal if record.runtime_id not in delete_ids
            ]
            excess = max(0, len(remaining) - global_limit)
            delete_ids.update(record.runtime_id for record in remaining[:excess])
        deleted = 0
        for runtime_id in delete_ids:
            try:
                deleted += bool(self._repository.delete_terminal(runtime_id))
            except Exception as exc:  # noqa: BLE001
                errors.append(f"runtime record delete failed ({runtime_id}): {exc}")
        return deleted

    def _prune_artifact_root(
        self,
        root: Path,
        *,
        max_age_days: float | None,
        max_bytes: int | None,
        protected_paths: set[Path],
        job_artifacts: bool,
        errors: list[str],
    ) -> tuple[int, int, int, int]:
        """Apply age then byte quota while retaining active/protected artifacts."""

        candidates = self._artifact_candidates(
            root,
            protected_paths=protected_paths,
            job_artifacts=job_artifacts,
            errors=errors,
        )
        total = sum(candidate.size for candidate in candidates)
        deleted = 0
        reclaimed = 0
        removed: set[Path] = set()
        cutoff = _now() - timedelta(days=max_age_days) if max_age_days is not None else None
        for candidate in candidates:
            if not candidate.eligible or cutoff is None or candidate.updated_at >= cutoff:
                continue
            if self._artifact_guard.delete_if_inactive(candidate.path, root, errors):
                removed.add(candidate.path)
                deleted += 1
                reclaimed += candidate.size
                total -= candidate.size
        if max_bytes is not None and total > max_bytes:
            for candidate in candidates:
                if total <= max_bytes:
                    break
                if not candidate.eligible or candidate.path in removed:
                    continue
                if self._artifact_guard.delete_if_inactive(candidate.path, root, errors):
                    removed.add(candidate.path)
                    deleted += 1
                    reclaimed += candidate.size
                    total -= candidate.size
        self._remove_empty_operation_parents(root, job_artifacts)
        shortfall = max(0, total - max_bytes) if max_bytes is not None else 0
        return deleted, reclaimed, max(0, total), shortfall

    def _artifact_candidates(
        self,
        root: Path,
        *,
        protected_paths: set[Path],
        job_artifacts: bool,
        errors: list[str],
    ) -> list[_ArtifactCandidate]:
        """Return direct job dirs or two-level operation dirs, oldest first."""

        resolved_root = root.resolve()
        if not resolved_root.exists():
            return []
        paths = (
            [path for path in resolved_root.iterdir() if path.is_dir()]
            if job_artifacts
            else [
                operation
                for source in resolved_root.iterdir()
                if source.is_dir() and not source.is_symlink()
                for operation in source.iterdir()
                if operation.is_dir()
            ]
        )
        candidates: list[_ArtifactCandidate] = []
        for path in paths:
            resolved = path.resolve()
            if path.is_symlink() or not _is_beneath(resolved, resolved_root):
                continue
            try:
                size = _tree_size(resolved)
                updated_at = datetime.fromtimestamp(
                    resolved.stat().st_mtime,
                    tz=timezone.utc,
                )
                eligible = resolved not in protected_paths
                if job_artifacts:
                    manifest = _read_json(resolved / "job.json")
                    if manifest is None:
                        eligible = False
                    else:
                        eligible = eligible and str(manifest.get("status")) in (
                            _JOB_TERMINAL_STATUSES
                        )
                        notification = manifest.get("notification")
                        if (
                            isinstance(notification, dict)
                            and notification.get("state") == "pending"
                        ):
                            eligible = False
                        updated_at = _parse_time(
                            manifest.get("updated_at") or manifest.get("finished_at")
                        ) or updated_at
                candidates.append(
                    _ArtifactCandidate(resolved, updated_at, size, eligible)
                )
            except OSError as exc:
                errors.append(f"artifact scan failed ({resolved}): {exc}")
        return sorted(candidates, key=lambda candidate: (candidate.updated_at, str(candidate.path)))

    @staticmethod
    def _remove_empty_operation_parents(root: Path, job_artifacts: bool) -> None:
        if job_artifacts or not root.exists():
            return
        for source in root.iterdir():
            if not source.is_dir() or source.is_symlink():
                continue
            try:
                source.rmdir()
            except OSError:
                pass


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _now_iso() -> str:
    return _now().isoformat()


def _parse_time(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)


def _record_time(record: RuntimeRecord) -> datetime:
    return _parse_time(record.updated_at) or datetime.min.replace(tzinfo=timezone.utc)


def _read_json(path: Path) -> dict[str, object] | None:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return payload if isinstance(payload, dict) else None


def _tree_size(root: Path) -> int:
    total = 0
    for path in root.rglob("*"):
        if path.is_file() and not path.is_symlink():
            total += path.stat().st_size
    return total


def _delete_reserved_dir(path: Path, root: Path, errors: list[str]) -> bool:
    """Recursively delete exactly one verified child artifact directory."""

    resolved = path.resolve()
    resolved_root = root.resolve()
    if not _is_beneath(resolved, resolved_root) or resolved == resolved_root:
        errors.append(f"refused artifact path outside reserved root: {resolved}")
        return False
    try:
        shutil.rmtree(resolved)
    except FileNotFoundError:
        return False
    except OSError as exc:
        errors.append(f"artifact delete failed ({resolved}): {exc}")
        return False
    return True


def _is_beneath(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
    except ValueError:
        return False
    return True
