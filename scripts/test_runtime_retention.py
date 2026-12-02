"""Focused checks for terminal-runtime retention and reserved-temp quotas."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time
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
        runtime_kind="subagent",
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


def _job(root: Path, signature: str, status: str, days_ago: float, size: int) -> Path:
    job_dir = root / signature
    job_dir.mkdir(parents=True)
    updated_at = _timestamp(days_ago)
    (job_dir / "manifest.json").write_text(
        json.dumps(
            {
                "schema_version": 2,
                "kind": "shell_job",
                "artifact_id": signature,
                "signature": signature,
                "session_id": "sess_retention",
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


def _operation(root: Path, artifact_id: str, days_ago: float, size: int) -> Path:
    operation_dir = root / artifact_id
    operation_dir.mkdir(parents=True)
    updated_at = _timestamp(days_ago)
    (operation_dir / "manifest.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "kind": "runtime_operation",
                "artifact_id": artifact_id,
                "session_id": "sess_retention",
                "status": "inactive",
                "updated_at": updated_at,
            }
        ),
        encoding="utf-8",
    )
    _write_bytes(operation_dir / "output.bin", size)
    old_epoch = (datetime.now(timezone.utc) - timedelta(days=days_ago)).timestamp()
    os.utime(operation_dir, (old_epoch, old_epoch))
    return operation_dir


def _internet(root: Path, artifact_id: str, days_ago: float, size: int) -> Path:
    artifact_dir = root / artifact_id
    artifact_dir.mkdir(parents=True)
    updated_at = _timestamp(days_ago)
    (artifact_dir / "manifest.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "kind": "internet_fetch",
                "artifact_id": artifact_id,
                "session_id": "sess_retention",
                "status": "inactive",
                "content_file": "content.txt",
                "updated_at": updated_at,
            }
        ),
        encoding="utf-8",
    )
    _write_bytes(artifact_dir / "content.txt", size)
    return artifact_dir


def main() -> int:
    with tempfile.TemporaryDirectory() as temp_dir:
        storage = FilesystemStorageProvider(Path(temp_dir))
        repository = storage.runtimes
        repository.save(_record("runtime_old", status="lost", days_ago=60))
        repository.save(_record("runtime_new", status="lost", days_ago=1))
        repository.save(_record("runtime_active", status="active", days_ago=60))
        repository.save(_record("runtime_protected", status="lost", days_ago=60))

        artifacts = storage.layout.session_temp_dir("sess_retention")
        old_operation = _operation(artifacts, "op_sig_old", 20, 64)
        protected_operation = _operation(artifacts, "op_sig_active", 1, 96)

        old_job = _job(artifacts, "sig_job_old", "succeeded", 20, 80)
        new_job = _job(artifacts, "sig_job_new", "failed", 1, 40)
        active_job = _job(artifacts, "sig_job_active", "running", 20, 100)
        pending_job = _job(artifacts, "sig_job_pending", "succeeded", 60, 20)
        pending_manifest = json.loads(
            (pending_job / "manifest.json").read_text(encoding="utf-8")
        )
        pending_manifest["notification"] = {
            "notification_id": "info_job_completion_pending",
            "state": "pending",
        }
        (pending_job / "manifest.json").write_text(
            json.dumps(pending_manifest), encoding="utf-8"
        )
        corrupt_job = artifacts / "sig_job_corrupt"
        _write_bytes(corrupt_job / "unknown.bin", 25)
        recent_internet = _internet(artifacts, "web_0123456789ab", 1, 70)

        job_quota = (
            _tree_size(new_job)
            + _tree_size(active_job)
            + _tree_size(pending_job)
            + _tree_size(corrupt_job)
        )
        operation_quota = _tree_size(protected_operation)
        manager = RuntimeRetentionManager(
            repository,
            storage.layout.iter_temp_artifact_roots,
            RuntimeRetentionPolicy(
                cleanup_interval_seconds=60,
                terminal_record_max_age_days=30,
                terminal_records_per_session=10,
                terminal_records_global=10,
                operation_artifact_max_age_days=None,
                operation_artifact_max_bytes=operation_quota,
                job_artifact_max_age_days=None,
                job_artifact_max_bytes=job_quota,
                internet_artifact_max_age_days=None,
                internet_artifact_max_bytes=None,
                temp_prompt_max_bytes=1,
            ),
            protected_runtime_ids=lambda: {"runtime_protected"},
            protected_artifact_paths=lambda: {protected_operation},
        )
        report = manager.cleanup()

        assert repository.load("runtime_old") is None
        assert repository.load("runtime_new") is not None
        assert repository.load("runtime_active") is not None
        assert repository.load("runtime_protected") is not None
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
        assert recent_internet.exists()
        temp_status = manager.temp_status()
        assert temp_status.cleanup_confirmation_required
        assert temp_status.reclaimable_bytes >= _tree_size(recent_internet)
        confirmed = manager.cleanup_confirmed()
        assert confirmed.deleted_artifacts >= 1
        assert confirmed.reclaimed_bytes >= 70
        assert not recent_internet.exists()
        assert report.reclaimed_bytes >= 144
        assert not report.errors

        # A quota smaller than protected/nonterminal artifacts reports the
        # shortfall instead of deleting data that may still be in use.
        protected_report = RuntimeRetentionManager(
            repository,
            storage.layout.iter_temp_artifact_roots,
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

        guarded_operation = _operation(artifacts, "op_sig_reused", 20, 16)
        guard = RuntimeArtifactGuard()
        guard.activate(guarded_operation)
        guarded_manager = RuntimeRetentionManager(
            repository,
            storage.layout.iter_temp_artifact_roots,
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

        # The janitor's first pass waits out its initial delay, off the startup
        # path; a wake during the delay folds into that single first pass.
        passes: list[float] = []
        delayed = RuntimeRetentionManager(
            repository,
            storage.layout.iter_temp_artifact_roots,
            RuntimeRetentionPolicy(cleanup_interval_seconds=60, initial_delay_seconds=0.4),
        )
        delayed.cleanup = lambda: passes.append(time.monotonic())  # type: ignore[method-assign]
        started = time.monotonic()
        delayed.start()
        delayed.request_cleanup()
        time.sleep(0.2)
        assert passes == [], "retention cleaned before its initial delay"
        deadline = time.monotonic() + 3.0
        while not passes and time.monotonic() < deadline:
            time.sleep(0.02)
        assert len(passes) == 1, passes
        assert passes[0] - started >= 0.35, passes[0] - started
        time.sleep(0.2)
        assert len(passes) == 1, "a wake during the delay started a second pass"
        delayed.stop()
        assert RuntimeRetentionPolicy.from_dict({}).initial_delay_seconds == 60.0
        assert (
            RuntimeRetentionPolicy.from_dict({"initial_delay_seconds": 0}).initial_delay_seconds
            == 0.0
        )
        print("retention waits out its initial delay: ok")

        print("runtime retention and artifact quota checks passed")
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
