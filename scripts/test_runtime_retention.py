"""Focused checks for terminal-runtime retention and reserved-temp quotas."""

from __future__ import annotations

import json
import os
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from aiix.domain.models import RuntimeRecord  # noqa: E402
from aiix.runtime.runtime_retention import (  # noqa: E402
    RuntimeArtifactGuard,
    RuntimeRetentionManager,
    RuntimeRetentionPolicy,
)
from aiix.storage.filesystem import FilesystemStorageProvider  # noqa: E402


def _timestamp(days_ago: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days_ago)).isoformat()


def _record(
    runtime_id: str,
    *,
    status: str,
    days_ago: float,
    session_id: str = "sess_retention",
) -> RuntimeRecord:
    timestamp = _timestamp(days_ago)
    return RuntimeRecord(
        runtime_id=runtime_id,
        runtime_kind="job",
        session_id=session_id,
        parent_runtime_id="runtime_parent",
        signature=f"sig_{runtime_id}",
        status=status,
        created_at=timestamp,
        updated_at=timestamp,
    )


def _write_bytes(path: Path, size: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * size)


def _tree_size(path: Path) -> int:
    return sum(item.stat().st_size for item in path.rglob("*") if item.is_file())


def _job(root: Path, job_id: str, status: str, days_ago: float, size: int) -> Path:
    job_dir = root / job_id
    job_dir.mkdir(parents=True)
    updated_at = _timestamp(days_ago)
    (job_dir / "job.json").write_text(
        json.dumps(
            {
                "job_id": job_id,
                "runtime_id": job_id,
                "status": status,
                "updated_at": updated_at,
            }
        ),
        encoding="utf-8",
    )
    _write_bytes(job_dir / "stdout.log", size)
    old_epoch = (datetime.now(timezone.utc) - timedelta(days=days_ago)).timestamp()
    os.utime(job_dir, (old_epoch, old_epoch))
    return job_dir


def main() -> int:
    with tempfile.TemporaryDirectory() as temp_dir:
        storage = FilesystemStorageProvider(Path(temp_dir))
        repository = storage.runtimes
        repository.save(_record("runtime_old", status="terminated", days_ago=60))
        repository.save(_record("runtime_new", status="terminated", days_ago=1))
        repository.save(_record("runtime_active", status="running", days_ago=60))
        repository.save(_record("runtime_protected", status="lost", days_ago=60))
        repository.save(
            _record("runtime_job_pending", status="terminated", days_ago=60)
        )

        operations = storage.layout.temp_dir / "operations"
        old_operation = operations / "runtime_source" / "sig_old"
        protected_operation = operations / "runtime_source" / "sig_active"
        _write_bytes(old_operation / "output.bin", 64)
        _write_bytes(protected_operation / "output.bin", 96)
        old_epoch = (datetime.now(timezone.utc) - timedelta(days=20)).timestamp()
        os.utime(old_operation, (old_epoch, old_epoch))

        jobs = storage.layout.temp_dir / "jobs"
        old_job = _job(jobs, "runtime_job_old", "succeeded", 20, 80)
        new_job = _job(jobs, "runtime_job_new", "failed", 1, 40)
        active_job = _job(jobs, "runtime_job_active", "running", 20, 100)
        pending_job = _job(jobs, "runtime_job_pending", "succeeded", 60, 20)
        pending_manifest = json.loads(
            (pending_job / "job.json").read_text(encoding="utf-8")
        )
        pending_manifest["notification"] = {
            "notification_id": "info_job_completion_pending",
            "state": "pending",
        }
        (pending_job / "job.json").write_text(
            json.dumps(pending_manifest), encoding="utf-8"
        )
        corrupt_job = jobs / "runtime_job_corrupt"
        _write_bytes(corrupt_job / "unknown.bin", 25)

        job_quota = (
            _tree_size(new_job)
            + _tree_size(active_job)
            + _tree_size(pending_job)
            + _tree_size(corrupt_job)
        )
        operation_quota = _tree_size(protected_operation)
        manager = RuntimeRetentionManager(
            repository,
            storage.layout.temp_dir,
            RuntimeRetentionPolicy(
                cleanup_interval_seconds=60,
                terminal_record_max_age_days=30,
                terminal_records_per_session=10,
                terminal_records_global=10,
                operation_artifact_max_age_days=None,
                operation_artifact_max_bytes=operation_quota,
                job_artifact_max_age_days=None,
                job_artifact_max_bytes=job_quota,
            ),
            protected_runtime_ids=lambda: {"runtime_protected"},
            protected_artifact_paths=lambda: {protected_operation},
        )
        report = manager.cleanup()

        assert repository.load("runtime_old") is None
        assert repository.load("runtime_new") is not None
        assert repository.load("runtime_active") is not None
        assert repository.load("runtime_protected") is not None
        assert repository.load("runtime_job_pending") is not None
        assert report.deleted_runtime_records == 1
        assert not repository.delete_terminal("runtime_active")

        assert not old_operation.exists()
        assert protected_operation.exists()
        assert report.deleted_operation_artifacts == 1

        assert not old_job.exists()
        assert new_job.exists()
        assert active_job.exists()
        assert pending_job.exists()
        assert corrupt_job.exists(), "corrupt artifacts must remain available for diagnosis"
        assert report.deleted_job_artifacts == 1
        assert report.reclaimed_bytes >= 144
        assert not report.errors

        # A quota smaller than protected/nonterminal artifacts reports the
        # shortfall instead of deleting data that may still be in use.
        protected_report = RuntimeRetentionManager(
            repository,
            storage.layout.temp_dir,
            RuntimeRetentionPolicy(
                cleanup_interval_seconds=60,
                terminal_record_max_age_days=None,
                terminal_records_per_session=None,
                terminal_records_global=None,
                operation_artifact_max_age_days=None,
                operation_artifact_max_bytes=1,
                job_artifact_max_age_days=None,
                job_artifact_max_bytes=1,
            ),
            protected_runtime_ids=lambda: {"runtime_active", "runtime_protected"},
            protected_artifact_paths=lambda: {protected_operation},
        ).cleanup()
        assert protected_operation.exists()
        assert active_job.exists()
        assert corrupt_job.exists()
        assert protected_report.quota_shortfall_bytes > 0

        guarded_operation = operations / "runtime_race" / "sig_reused"
        _write_bytes(guarded_operation / "active.bin", 16)
        guard = RuntimeArtifactGuard()
        guard.activate(guarded_operation)
        guarded_manager = RuntimeRetentionManager(
            repository,
            storage.layout.temp_dir,
            RuntimeRetentionPolicy(
                cleanup_interval_seconds=60,
                terminal_record_max_age_days=None,
                terminal_records_per_session=None,
                terminal_records_global=None,
                operation_artifact_max_age_days=None,
                operation_artifact_max_bytes=0,
                job_artifact_max_age_days=None,
                job_artifact_max_bytes=None,
            ),
            artifact_guard=guard,
        )
        guarded_manager.cleanup()
        assert guarded_operation.exists()
        guard.deactivate(guarded_operation)
        guarded_manager.cleanup()
        assert not guarded_operation.exists()

        # The repository refuses path traversal on destructive operations.
        try:
            repository.delete_terminal("../outside")
        except ValueError:
            pass
        else:
            raise AssertionError("Runtime repository deletion accepted a path escape.")

        print("runtime retention and artifact quota checks passed")
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
