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

    This service enforces one active run per agent. Multiple agents may run inside
    one session, and all runs remain stored in that self-contained session file.
    """

    def __init__(self, storage: StorageProvider) -> None:
        """Store the storage provider used by the service."""

        self._storage = storage

    def start_run(
        self,
        session_id: str,
        run_id: str | None = None,
        agent_id: str | None = None,
    ) -> RunRecord:
        """Create a run after checking for active work on the same agent."""

        session = self._storage.sessions.load(session_id)
        if session is None:
            raise RunNotFoundError(f"Cannot start run for unknown session: {session_id}")

        resolved_agent_id = agent_id or session.main_agent_id
        agent = session.agents.get(resolved_agent_id)
        if agent is None:
            raise RunNotFoundError(
                f"Cannot start run for unknown agent '{resolved_agent_id}' "
                f"in session '{session_id}'."
            )

        active_run = self._find_active(agent.runs)
        if active_run is not None:
            raise ActiveRunExistsError(
                f"Agent '{resolved_agent_id}' in session '{session_id}' already "
                f"has an active run '{active_run.run_id}'."
            )

        run = RunRecord(
            run_id=run_id or f"run_{uuid4().hex[:12]}",
            status="starting",
            started_at=utc_now_iso(),
            finished_at=None,
        )
        agent.runs.append(run)
        agent.updated_at = utc_now_iso()
        session.status = "active"
        session.updated_at = utc_now_iso()
        self._storage.sessions.save(session)
        return run

    def get_run(self, run_id: str) -> RunRecord:
        """Load one run or raise a clear domain error."""

        for session in self._storage.sessions.list_all():
            for agent in session.agents.values():
                for run in agent.runs:
                    if run.run_id == run_id:
                        return run
        raise RunNotFoundError(f"Unknown run: {run_id}")

    def list_runs(
        self,
        session_id: str,
        agent_id: str | None = None,
        *,
        include_all_agents: bool = False,
    ) -> list[RunRecord]:
        """Return runs for one agent, or all agents when requested."""

        session = self._storage.sessions.load(session_id)
        if session is None:
            return []
        if include_all_agents:
            return [run for agent in session.agents.values() for run in agent.runs]
        resolved_agent_id = agent_id or session.main_agent_id
        agent = session.agents.get(resolved_agent_id)
        return list(agent.runs) if agent is not None else []

    def get_active_run(
        self,
        session_id: str,
        agent_id: str | None = None,
    ) -> RunRecord | None:
        """Return the current active run for one session agent."""

        session = self._storage.sessions.load(session_id)
        if session is None:
            return None
        agent = session.agents.get(agent_id or session.main_agent_id)
        return self._find_active(agent.runs) if agent is not None else None

    def update_run_status(self, run_id: str, status: str) -> RunRecord:
        """Change a run status and set completion time when appropriate."""

        for session in self._storage.sessions.list_all():
            for agent in session.agents.values():
                for run in agent.runs:
                    if run.run_id != run_id:
                        continue
                    run.status = status
                    if status not in ACTIVE_RUN_STATUSES:
                        run.finished_at = utc_now_iso()
                    timestamp = utc_now_iso()
                    agent.updated_at = timestamp
                    session.status = (
                        "active"
                        if any(
                            self._find_active(candidate.runs) is not None
                            for candidate in session.agents.values()
                        )
                        else "idle"
                    )
                    session.updated_at = timestamp
                    self._storage.sessions.save(session)
                    return run
        raise RunNotFoundError(f"Unknown run: {run_id}")

    @staticmethod
    def _find_active(runs: list[RunRecord]) -> RunRecord | None:
        """Return the most recent run still in an active status."""

        for run in reversed(runs):
            if run.status in ACTIVE_RUN_STATUSES:
                return run
        return None

    def complete_run(self, run_id: str) -> RunRecord:
        """Mark a run as completed."""

        return self.update_run_status(run_id, "completed")

    def fail_run(self, run_id: str) -> RunRecord:
        """Mark a run as failed."""

        return self.update_run_status(run_id, "failed")

    def interrupt_run(self, run_id: str) -> RunRecord:
        """Mark a run as interrupted."""

        return self.update_run_status(run_id, "interrupted")
