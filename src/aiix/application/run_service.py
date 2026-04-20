"""Run service for the aiix prototype."""

from __future__ import annotations

from uuid import uuid4

from aiix.domain.models import RunRecord
from aiix.domain.protocol import utc_now_iso
from aiix.storage.base import StorageProvider

ACTIVE_RUN_STATUSES = {"starting", "running", "waiting", "waiting_instruction"}


class RunNotFoundError(RuntimeError):
    """Raised when a requested run does not exist."""


class ActiveRunExistsError(RuntimeError):
    """Raised when a session already has an active run."""


class RunService:
    """Own run lifecycle rules for the backend.

    This service enforces the prototype rule that only one run may be active
    in a session at a time.
    """

    def __init__(self, storage: StorageProvider) -> None:
        """Store the storage provider used by the service."""

        self._storage = storage

    def start_run(self, session_id: str, run_id: str | None = None) -> RunRecord:
        """Create and persist a new run after checking for active work."""

        if self._storage.sessions.load(session_id) is None:
            raise RunNotFoundError(f"Cannot start run for unknown session: {session_id}")

        active_run = self.get_active_run(session_id)
        if active_run is not None:
            raise ActiveRunExistsError(
                f"Session '{session_id}' already has an active run '{active_run.run_id}'."
            )

        run = RunRecord(
            run_id=run_id or f"run_{uuid4().hex[:12]}",
            session_id=session_id,
            status="starting",
            started_at=utc_now_iso(),
            finished_at=None,
        )
        self._storage.runs.save(run)
        session = self._storage.sessions.load(session_id)
        if session is not None:
            session.status = "active"
            session.updated_at = utc_now_iso()
            self._storage.sessions.save(session)
        return run

    def get_run(self, run_id: str) -> RunRecord:
        """Load one run or raise a clear domain error."""

        run = self._storage.runs.load(run_id)
        if run is None:
            raise RunNotFoundError(f"Unknown run: {run_id}")
        return run

    def list_runs(self, session_id: str) -> list[RunRecord]:
        """Return stored runs for one session."""

        return self._storage.runs.list_by_session(session_id)

    def get_active_run(self, session_id: str) -> RunRecord | None:
        """Return the current active run for a session if one exists."""

        runs = self._storage.runs.list_by_session(session_id)
        for run in reversed(runs):
            if run.status in ACTIVE_RUN_STATUSES:
                return run
        return None

    def update_run_status(self, run_id: str, status: str) -> RunRecord:
        """Change a run status and set completion time when appropriate."""

        run = self.get_run(run_id)
        run.status = status
        if status not in ACTIVE_RUN_STATUSES:
            run.finished_at = utc_now_iso()
        self._storage.runs.save(run)

        session = self._storage.sessions.load(run.session_id)
        if session is not None:
            session.status = "active" if status in ACTIVE_RUN_STATUSES else "idle"
            session.updated_at = utc_now_iso()
            self._storage.sessions.save(session)
        return run

    def complete_run(self, run_id: str) -> RunRecord:
        """Mark a run as completed."""

        return self.update_run_status(run_id, "completed")

    def fail_run(self, run_id: str) -> RunRecord:
        """Mark a run as failed."""

        return self.update_run_status(run_id, "failed")

    def interrupt_run(self, run_id: str) -> RunRecord:
        """Mark a run as interrupted."""

        return self.update_run_status(run_id, "interrupted")
