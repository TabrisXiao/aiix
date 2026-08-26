"""Private durable storage and state transitions for the workflow module."""

from __future__ import annotations

from copy import deepcopy
import hashlib
import json
import os
from pathlib import Path
import threading
from typing import Any, Callable
from uuid import uuid4

from aiix.domain.protocol import utc_now_iso
from aiix.modules import ModuleTaskFlowNode, ModuleTaskFlowSnapshot
from aiix.unit import UnitStatus, UnitStatusCode

from .graph import (
    WorkflowValidationError,
    apply_patch_operations,
    new_node_run,
    normalize_definition,
    ready_node_ids,
)


WORKFLOW_SCHEMA_VERSION = 1
TERMINAL_NODE_STATUSES = frozenset(
    {"succeeded", "failed", "blocked", "skipped", "cancelled", "interrupted"}
)


class WorkflowNotFoundError(KeyError):
    """Report a missing workflow in one session's private module state."""


class WorkflowConflictError(RuntimeError):
    """Report a stale revision or state transition."""


class WorkflowStore:
    """Own workflow files and serialize all module-state mutation."""

    def __init__(self, data_dir: Path, settings: dict[str, Any]) -> None:
        self.data_dir = data_dir.resolve()
        self.sessions_dir = self.data_dir / "sessions"
        self.max_nodes = _positive_int(settings.get("max_nodes", 100), "max_nodes")
        self.max_audit_events = _positive_int(
            settings.get("max_audit_events", 500), "max_audit_events"
        )
        default_mode = str(settings.get("default_advance_mode", "automatic"))
        if default_mode not in {"automatic", "review_each_node"}:
            raise WorkflowValidationError(
                "workflow default_advance_mode must be automatic or review_each_node."
            )
        self.default_advance_mode = default_mode
        self._lock = threading.RLock()
        self._started = False
        self._last_error = ""
        self._task_flow_listeners: list[Callable[[ModuleTaskFlowSnapshot], None]] = []

    def start(self) -> None:
        """Create the private root and reconcile work interrupted by a restart."""

        with self._lock:
            if self._started:
                return
            self.sessions_dir.mkdir(parents=True, exist_ok=True)
            self._last_error = ""
            try:
                self._reconcile_interrupted_locked()
            except Exception as exc:  # noqa: BLE001
                self._last_error = str(exc)
                raise
            self._started = True
            for path in self.sessions_dir.glob("*/workflows/wf_*.json"):
                self._notify_task_flow_locked(self._load_path_locked(path))

    def stop(self) -> None:
        with self._lock:
            self._started = False

    def check_status(self) -> UnitStatus:
        if self._last_error:
            return UnitStatus(UnitStatusCode.ERROR, self._last_error)
        return UnitStatus(UnitStatusCode.GOOD)

    def subscribe_task_flow(
        self, listener: Callable[[ModuleTaskFlowSnapshot], None]
    ) -> Callable[[], None]:
        """Subscribe to complete workflow snapshots for frontend projection."""

        if not callable(listener):
            raise TypeError("A workflow task-flow listener must be callable.")
        with self._lock:
            self._task_flow_listeners.append(listener)
        removed = False

        def remove() -> None:
            nonlocal removed
            with self._lock:
                if removed:
                    return
                removed = True
                try:
                    self._task_flow_listeners.remove(listener)
                except ValueError:
                    pass

        return remove

    def validate_definition(self, arguments: dict[str, object]) -> dict[str, Any]:
        """Validate model-facing create arguments without saving them."""

        return normalize_definition(
            title=arguments.get("title"),
            goal=arguments.get("goal"),
            terminal_node_id=arguments.get("terminal_node_id"),
            nodes=arguments.get("nodes"),
            advance_mode=arguments.get("advance_mode", self.default_advance_mode),
            failure_policy=arguments.get("failure_policy", "pause"),
            max_nodes=self.max_nodes,
        )

    def create(
        self,
        session_id: str,
        arguments: dict[str, object],
        *,
        actor: str,
    ) -> dict[str, Any]:
        definition = self.validate_definition(arguments)
        now = utc_now_iso()
        workflow_id = f"wf_{uuid4().hex}"
        workflow = {
            "schema_version": WORKFLOW_SCHEMA_VERSION,
            "workflow_id": workflow_id,
            "session_id": session_id,
            "revision": 1,
            "definition": definition,
            "run": {
                "status": "draft",
                "current_node_id": None,
                "review_node_id": None,
                "driver_runtime_id": None,
                "agent_runtime_id": None,
                "last_error": None,
                "nodes": {
                    node_id: new_node_run() for node_id in definition["nodes"]
                },
            },
            "retired_node_ids": [],
            "audit": [],
            "created_at": now,
            "updated_at": now,
        }
        self._append_audit(workflow, actor, "created", {"revision": 1})
        with self._lock:
            self._save_locked(workflow)
            if self._read_index_locked(session_id).get("active_workflow_id") is None:
                self._write_index_locked(session_id, workflow_id)
        return deepcopy(workflow)

    def get(self, session_id: str, workflow_id: str | None = None) -> dict[str, Any]:
        with self._lock:
            resolved_id = workflow_id or self._active_id_locked(session_id)
            if not resolved_id:
                raise WorkflowNotFoundError("No active workflow exists for this session.")
            return deepcopy(self._load_locked(session_id, resolved_id))

    def list(self, session_id: str) -> list[dict[str, Any]]:
        with self._lock:
            root = self._workflow_dir(session_id)
            if not root.exists():
                return []
            summaries = []
            for path in sorted(root.glob("wf_*.json")):
                workflow = self._load_path_locked(path)
                summaries.append(self.summary(workflow))
            return summaries

    def patch(
        self,
        session_id: str,
        workflow_id: str,
        base_revision: int,
        operations: object,
        *,
        actor: str,
    ) -> dict[str, Any]:
        with self._lock:
            workflow = self._load_locked(session_id, workflow_id)
            if int(workflow["revision"]) != int(base_revision):
                raise WorkflowConflictError(
                    f"Workflow revision conflict: expected {base_revision}, "
                    f"current revision is {workflow['revision']}."
                )
            candidate = deepcopy(workflow)
            definition, retired = apply_patch_operations(
                candidate["definition"],
                candidate["run"]["nodes"],
                candidate["retired_node_ids"],
                operations,
                max_nodes=self.max_nodes,
            )
            candidate["definition"] = definition
            candidate["retired_node_ids"] = retired
            candidate["revision"] = int(candidate["revision"]) + 1
            candidate["updated_at"] = utc_now_iso()
            self._append_audit(
                candidate,
                actor,
                "patched",
                {"operations": deepcopy(operations), "revision": candidate["revision"]},
            )
            self._save_locked(candidate)
            return deepcopy(candidate)

    def start_driver(
        self,
        session_id: str,
        workflow_id: str,
        *,
        driver_runtime_id: str,
        agent_runtime_id: str,
        resume: bool,
        actor: str,
    ) -> dict[str, Any]:
        with self._lock:
            workflow = self._load_locked(session_id, workflow_id)
            self._validate_driver_start_locked(workflow, resume=resume)
            workflow["run"].update(
                {
                    "status": "running",
                    "driver_runtime_id": driver_runtime_id,
                    "agent_runtime_id": agent_runtime_id,
                    "last_error": None,
                }
            )
            workflow["updated_at"] = utc_now_iso()
            self._append_audit(
                workflow,
                actor,
                "resumed" if resume else "started",
                {"driver_runtime_id": driver_runtime_id},
            )
            self._save_locked(workflow)
            self._write_index_locked(session_id, workflow_id)
            return deepcopy(workflow)

    def validate_driver_start(
        self, session_id: str, workflow_id: str, *, resume: bool
    ) -> dict[str, Any]:
        """Validate start/resume before a tool creates a driver wrapper."""

        with self._lock:
            workflow = self._load_locked(session_id, workflow_id)
            self._validate_driver_start_locked(workflow, resume=resume)
            return deepcopy(workflow)

    def claim_next_node(self, session_id: str, workflow_id: str) -> dict[str, Any]:
        """Atomically claim at most one ready node for the serial driver."""

        with self._lock:
            workflow = self._load_locked(session_id, workflow_id)
            run = workflow["run"]
            if run["status"] != "running":
                return {"action": "idle", "workflow": deepcopy(workflow)}
            current_id = run.get("current_node_id")
            if current_id and run["nodes"].get(current_id, {}).get("status") in {
                "running",
                "awaiting_review",
            }:
                return {"action": "idle", "workflow": deepcopy(workflow)}
            ready = ready_node_ids(workflow)
            if not ready:
                terminal = workflow["definition"]["terminal_node_id"]
                if run["nodes"][terminal]["status"] == "succeeded":
                    run["status"] = "completed"
                    run["driver_runtime_id"] = None
                    action = "completed"
                else:
                    run["status"] = "blocked"
                    run["last_error"] = "No node is ready and the terminal node is incomplete."
                    run["driver_runtime_id"] = None
                    action = "blocked"
                workflow["updated_at"] = utc_now_iso()
                self._append_audit(workflow, "system", action, {})
                self._save_locked(workflow)
                return {"action": action, "workflow": deepcopy(workflow)}

            node_id = ready[0]
            node = workflow["definition"]["nodes"][node_id]
            node_run = run["nodes"][node_id]
            now = utc_now_iso()
            run["current_node_id"] = node_id
            if node["kind"] == "human_gate":
                node_run["status"] = "awaiting_review"
                node_run["started_at"] = now
                run["status"] = "awaiting_review"
                run["review_node_id"] = node_id
                run["driver_runtime_id"] = None
                action = "human_gate"
                attempt_id = None
            else:
                node_run["status"] = "running"
                node_run["attempt"] = int(node_run.get("attempt", 0)) + 1
                attempt_id = f"attempt_{uuid4().hex}"
                node_run["attempt_id"] = attempt_id
                node_run["definition_revision"] = workflow["revision"]
                node_run["started_at"] = now
                node_run["finished_at"] = None
                node_run["summary"] = ""
                node_run["criteria"] = []
                node_run["evidence"] = []
                node_run["error"] = None
                action = "dispatch"
            workflow["updated_at"] = now
            self._append_audit(
                workflow,
                "system",
                "node_started" if action == "dispatch" else "human_gate_ready",
                {"node_id": node_id, "attempt_id": attempt_id},
            )
            self._save_locked(workflow)
            return {
                "action": action,
                "workflow": deepcopy(workflow),
                "node": deepcopy(node),
                "node_run": deepcopy(node_run),
            }

    def release_claim(
        self,
        session_id: str,
        workflow_id: str,
        node_id: str,
        attempt_id: str,
        error: str,
    ) -> None:
        """Return work to pending when its agent package was never admitted."""

        with self._lock:
            workflow = self._load_locked(session_id, workflow_id)
            node_run = workflow["run"]["nodes"].get(node_id)
            if not node_run or node_run.get("attempt_id") != attempt_id:
                return
            node_run["status"] = "pending"
            node_run["attempt_id"] = None
            node_run["started_at"] = None
            node_run["error"] = error
            workflow["run"].update(
                {"status": "paused", "current_node_id": None, "last_error": error}
            )
            workflow["updated_at"] = utc_now_iso()
            self._append_audit(
                workflow, "system", "node_admission_failed", {"node_id": node_id, "error": error}
            )
            self._save_locked(workflow)

    def complete_node(
        self,
        session_id: str,
        workflow_id: str,
        *,
        node_id: str,
        attempt_id: str,
        outcome: str,
        summary: str,
        criteria: object,
        evidence: object,
        actor: str,
    ) -> dict[str, Any]:
        """Persist an idempotent structured completion for one active attempt."""

        validated = self.validate_completion(
            session_id,
            workflow_id,
            node_id=node_id,
            attempt_id=attempt_id,
            outcome=outcome,
            summary=summary,
            criteria=criteria,
            evidence=evidence,
        )
        normalized_summary = validated["summary"]
        normalized_criteria = validated["criteria"]
        normalized_evidence = validated["evidence"]

        with self._lock:
            workflow = self._load_locked(session_id, workflow_id)
            node = workflow["definition"]["nodes"].get(node_id)
            if node is None:
                raise WorkflowValidationError(f"Unknown workflow node: {node_id}")
            node_run = workflow["run"]["nodes"][node_id]
            if node_run.get("attempt_id") != attempt_id:
                raise WorkflowConflictError("Node attempt_id does not match the active attempt.")
            if node_run["status"] in TERMINAL_NODE_STATUSES:
                return deepcopy(workflow)
            if node_run["status"] != "running":
                raise WorkflowConflictError(
                    f"Node '{node_id}' is not running; status is '{node_run['status']}'."
                )
            if outcome == "succeeded":
                self._validate_success_criteria(node, normalized_criteria)

            now = utc_now_iso()
            node_run.update(
                {
                    "status": outcome,
                    "finished_at": now,
                    "summary": normalized_summary,
                    "criteria": normalized_criteria,
                    "evidence": normalized_evidence,
                    "error": normalized_summary if outcome != "succeeded" else None,
                }
            )
            run = workflow["run"]
            run["current_node_id"] = None
            terminal = workflow["definition"]["terminal_node_id"]
            if node_id == terminal and outcome == "succeeded":
                run.update(
                    {"status": "completed", "review_node_id": None, "driver_runtime_id": None}
                )
            elif outcome == "blocked":
                run.update(
                    {
                        "status": "blocked",
                        "driver_runtime_id": None,
                        "last_error": normalized_summary,
                    }
                )
            elif outcome == "failed" and workflow["definition"]["failure_policy"] == "pause":
                run.update(
                    {
                        "status": "paused",
                        "driver_runtime_id": None,
                        "last_error": normalized_summary,
                    }
                )
            elif (
                outcome == "succeeded"
                and workflow["definition"]["advance_mode"] == "review_each_node"
            ):
                run.update(
                    {
                        "status": "awaiting_review",
                        "review_node_id": node_id,
                        "driver_runtime_id": None,
                    }
                )
            else:
                run.update({"status": "running", "review_node_id": None})
            workflow["updated_at"] = now
            self._append_audit(
                workflow,
                actor,
                "node_completed",
                {"node_id": node_id, "attempt_id": attempt_id, "outcome": outcome},
            )
            self._save_locked(workflow)
            return deepcopy(workflow)

    def validate_completion(
        self,
        session_id: str,
        workflow_id: str,
        *,
        node_id: str,
        attempt_id: str,
        outcome: str,
        summary: str,
        criteria: object,
        evidence: object,
    ) -> dict[str, Any]:
        """Validate a completion before its transcript-commit callback mutates state."""

        if outcome not in {"succeeded", "failed", "blocked"}:
            raise WorkflowValidationError(
                "outcome must be succeeded, failed, or blocked."
            )
        normalized_summary = str(summary or "").strip()
        if not normalized_summary:
            raise WorkflowValidationError("A node completion requires a summary.")
        if not isinstance(criteria, list):
            raise WorkflowValidationError("criteria must be an array.")
        if not isinstance(evidence, list):
            raise WorkflowValidationError("evidence must be an array.")
        normalized_criteria = [dict(item) for item in criteria if isinstance(item, dict)]
        normalized_evidence = [dict(item) for item in evidence if isinstance(item, dict)]
        if len(normalized_criteria) != len(criteria) or len(normalized_evidence) != len(evidence):
            raise WorkflowValidationError("criteria and evidence entries must be objects.")
        with self._lock:
            workflow = self._load_locked(session_id, workflow_id)
            node = workflow["definition"]["nodes"].get(node_id)
            if node is None:
                raise WorkflowValidationError(f"Unknown workflow node: {node_id}")
            node_run = workflow["run"]["nodes"][node_id]
            if node_run.get("attempt_id") != attempt_id:
                raise WorkflowConflictError("Node attempt_id does not match the active attempt.")
            if node_run["status"] not in {"running", *TERMINAL_NODE_STATUSES}:
                raise WorkflowConflictError(
                    f"Node '{node_id}' is not running; status is '{node_run['status']}'."
                )
            if outcome == "succeeded":
                self._validate_success_criteria(node, normalized_criteria)
        return {
            "summary": normalized_summary,
            "criteria": normalized_criteria,
            "evidence": normalized_evidence,
        }

    def approve(self, session_id: str, workflow_id: str, *, actor: str) -> dict[str, Any]:
        with self._lock:
            workflow = self._load_locked(session_id, workflow_id)
            run = workflow["run"]
            review_node_id = run.get("review_node_id")
            if not review_node_id:
                raise WorkflowConflictError("The workflow has no node awaiting review.")
            node = workflow["definition"]["nodes"][review_node_id]
            node_run = run["nodes"][review_node_id]
            now = utc_now_iso()
            if node["kind"] == "human_gate" and node_run["status"] == "awaiting_review":
                node_run.update(
                    {
                        "status": "succeeded",
                        "finished_at": now,
                        "summary": "Approved by the workflow supervisor.",
                        "criteria": [
                            {"criterion": item, "passed": True, "evidence": [{"type": "approval"}]}
                            for item in node["acceptance_criteria"]
                        ],
                        "evidence": [{"type": "approval", "actor": actor}],
                    }
                )
                run["current_node_id"] = None
            elif node_run["status"] != "succeeded":
                raise WorkflowConflictError(
                    f"Node '{review_node_id}' is not ready for approval."
                )
            run["review_node_id"] = None
            if review_node_id == workflow["definition"]["terminal_node_id"]:
                run["status"] = "completed"
                run["driver_runtime_id"] = None
            else:
                run["status"] = "running"
            workflow["updated_at"] = now
            self._append_audit(workflow, actor, "node_approved", {"node_id": review_node_id})
            self._save_locked(workflow)
            return deepcopy(workflow)

    def retry_node(
        self, session_id: str, workflow_id: str, node_id: str, *, actor: str
    ) -> dict[str, Any]:
        with self._lock:
            workflow = self._load_locked(session_id, workflow_id)
            node_run = workflow["run"]["nodes"].get(node_id)
            if node_run is None:
                raise WorkflowValidationError(f"Unknown workflow node: {node_id}")
            if node_run["status"] not in {"failed", "blocked", "interrupted"}:
                raise WorkflowConflictError(
                    f"Node '{node_id}' cannot be retried from status '{node_run['status']}'."
                )
            attempts = int(node_run.get("attempt", 0))
            workflow["run"]["nodes"][node_id] = new_node_run()
            workflow["run"]["nodes"][node_id]["attempt"] = attempts
            workflow["run"].update(
                {
                    "status": "paused",
                    "current_node_id": None,
                    "review_node_id": None,
                    "last_error": None,
                }
            )
            workflow["updated_at"] = utc_now_iso()
            self._append_audit(workflow, actor, "node_retry_requested", {"node_id": node_id})
            self._save_locked(workflow)
            return deepcopy(workflow)

    def pause(self, session_id: str, workflow_id: str, *, actor: str) -> dict[str, Any]:
        with self._lock:
            workflow = self._load_locked(session_id, workflow_id)
            run = workflow["run"]
            if run["status"] in {"completed", "cancelled", "draft"}:
                raise WorkflowConflictError(
                    f"Cannot pause workflow from status '{run['status']}'."
                )
            current = run.get("current_node_id")
            if current and run["nodes"][current]["status"] == "running":
                run["nodes"][current].update(
                    {"status": "interrupted", "finished_at": utc_now_iso(), "error": "paused"}
                )
            run.update(
                {"status": "paused", "current_node_id": None, "driver_runtime_id": None}
            )
            workflow["updated_at"] = utc_now_iso()
            self._append_audit(workflow, actor, "paused", {})
            self._save_locked(workflow)
            return deepcopy(workflow)

    def cancel(self, session_id: str, workflow_id: str, *, actor: str) -> dict[str, Any]:
        with self._lock:
            workflow = self._load_locked(session_id, workflow_id)
            run = workflow["run"]
            if run["status"] == "completed":
                raise WorkflowConflictError("A completed workflow cannot be cancelled.")
            current = run.get("current_node_id")
            if current and run["nodes"][current]["status"] in {"running", "awaiting_review"}:
                run["nodes"][current].update(
                    {"status": "cancelled", "finished_at": utc_now_iso(), "error": "cancelled"}
                )
            run.update(
                {
                    "status": "cancelled",
                    "current_node_id": None,
                    "review_node_id": None,
                    "driver_runtime_id": None,
                }
            )
            workflow["updated_at"] = utc_now_iso()
            self._append_audit(workflow, actor, "cancelled", {})
            self._save_locked(workflow)
            return deepcopy(workflow)

    def driver_failed(self, session_id: str, workflow_id: str, error: str) -> None:
        with self._lock:
            workflow = self._load_locked(session_id, workflow_id)
            if workflow["run"]["status"] in {"completed", "cancelled"}:
                return
            workflow["run"].update(
                {"status": "paused", "driver_runtime_id": None, "last_error": error}
            )
            workflow["updated_at"] = utc_now_iso()
            self._append_audit(workflow, "system", "driver_failed", {"error": error})
            self._save_locked(workflow)

    def rebind_driver(
        self,
        session_id: str,
        workflow_id: str,
        *,
        driver_runtime_id: str,
        agent_runtime_id: str,
    ) -> dict[str, Any]:
        """Attach a replacement live driver after an approval boundary."""

        with self._lock:
            workflow = self._load_locked(session_id, workflow_id)
            if workflow["run"]["status"] != "running":
                raise WorkflowConflictError(
                    "A replacement driver can attach only to a running workflow."
                )
            workflow["run"]["driver_runtime_id"] = driver_runtime_id
            workflow["run"]["agent_runtime_id"] = agent_runtime_id
            workflow["updated_at"] = utc_now_iso()
            self._append_audit(
                workflow,
                "system",
                "driver_rebound",
                {"driver_runtime_id": driver_runtime_id},
            )
            self._save_locked(workflow)
            return deepcopy(workflow)

    @staticmethod
    def summary(workflow: dict[str, Any]) -> dict[str, Any]:
        runs = workflow["run"]["nodes"]
        counts: dict[str, int] = {}
        for run in runs.values():
            status = str(run["status"])
            counts[status] = counts.get(status, 0) + 1
        return {
            "workflow_id": workflow["workflow_id"],
            "title": workflow["definition"]["title"],
            "goal": workflow["definition"]["goal"],
            "revision": workflow["revision"],
            "status": workflow["run"]["status"],
            "current_node_id": workflow["run"].get("current_node_id"),
            "review_node_id": workflow["run"].get("review_node_id"),
            "node_counts": counts,
            "ready_node_ids": ready_node_ids(workflow),
            "updated_at": workflow["updated_at"],
        }

    def _validate_success_criteria(
        self, node: dict[str, Any], criteria: list[dict[str, Any]]
    ) -> None:
        by_text = {
            str(item.get("criterion") or "").strip(): item
            for item in criteria
        }
        missing = [item for item in node["acceptance_criteria"] if item not in by_text]
        failed = [
            item
            for item in node["acceptance_criteria"]
            if item in by_text and by_text[item].get("passed") is not True
        ]
        if missing or failed:
            details = []
            if missing:
                details.append("missing: " + "; ".join(missing))
            if failed:
                details.append("not passed: " + "; ".join(failed))
            raise WorkflowValidationError(
                "A succeeded node must pass every acceptance criterion ("
                + ", ".join(details)
                + ")."
            )

    def _validate_driver_start_locked(
        self, workflow: dict[str, Any], *, resume: bool
    ) -> None:
        status = workflow["run"]["status"]
        allowed = {"paused", "blocked"} if resume else {"draft"}
        if status not in allowed:
            action = "resume" if resume else "start"
            raise WorkflowConflictError(
                f"Cannot {action} workflow '{workflow['workflow_id']}' from status '{status}'."
            )
        if any(
            node["status"] in {"running", "interrupted"}
            for node in workflow["run"]["nodes"].values()
        ):
            raise WorkflowConflictError(
                "Retry or resolve interrupted workflow nodes before resuming."
            )
        active_id = self._active_id_locked(workflow["session_id"])
        if active_id and active_id != workflow["workflow_id"]:
            active = self._load_locked(workflow["session_id"], active_id)
            if active["run"]["status"] not in {"completed", "cancelled"}:
                raise WorkflowConflictError(
                    f"Workflow '{active_id}' is already active for this session."
                )

    def _reconcile_interrupted_locked(self) -> None:
        if not self.sessions_dir.exists():
            return
        for path in self.sessions_dir.glob("*/workflows/wf_*.json"):
            workflow = self._load_path_locked(path)
            run = workflow["run"]
            changed = bool(run.get("driver_runtime_id"))
            run["driver_runtime_id"] = None
            for node_run in run["nodes"].values():
                if node_run["status"] == "running":
                    node_run.update(
                        {
                            "status": "interrupted",
                            "finished_at": utc_now_iso(),
                            "error": "AIIX restarted during node execution.",
                        }
                    )
                    changed = True
            if run["status"] == "running":
                run["status"] = "paused"
                run["current_node_id"] = None
                run["last_error"] = "AIIX restarted; retry interrupted nodes before resuming."
                changed = True
            if changed:
                workflow["updated_at"] = utc_now_iso()
                self._append_audit(workflow, "system", "startup_reconciled", {})
                self._save_locked(workflow)

    def _append_audit(
        self, workflow: dict[str, Any], actor: str, event: str, details: dict[str, Any]
    ) -> None:
        workflow["audit"].append(
            {
                "event_id": f"event_{uuid4().hex}",
                "event": event,
                "actor": actor,
                "timestamp": utc_now_iso(),
                "details": details,
            }
        )
        if len(workflow["audit"]) > self.max_audit_events:
            workflow["audit"] = workflow["audit"][-self.max_audit_events :]

    def _session_root(self, session_id: str) -> Path:
        digest = hashlib.sha256(session_id.encode("utf-8")).hexdigest()[:32]
        return self.sessions_dir / digest

    def _workflow_dir(self, session_id: str) -> Path:
        return self._session_root(session_id) / "workflows"

    def _workflow_path(self, session_id: str, workflow_id: str) -> Path:
        if not workflow_id.startswith("wf_") or not workflow_id[3:].isalnum():
            raise WorkflowValidationError("Invalid workflow_id.")
        return self._workflow_dir(session_id) / f"{workflow_id}.json"

    def _load_locked(self, session_id: str, workflow_id: str) -> dict[str, Any]:
        path = self._workflow_path(session_id, workflow_id)
        if not path.is_file():
            raise WorkflowNotFoundError(
                f"Unknown workflow '{workflow_id}' for session '{session_id}'."
            )
        workflow = self._load_path_locked(path)
        if workflow.get("session_id") != session_id:
            raise WorkflowValidationError("Workflow session ownership mismatch.")
        return workflow

    @staticmethod
    def _load_path_locked(path: Path) -> dict[str, Any]:
        payload = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(payload, dict):
            raise WorkflowValidationError(f"Workflow file is not an object: {path}")
        if int(payload.get("schema_version", 0)) != WORKFLOW_SCHEMA_VERSION:
            raise WorkflowValidationError(f"Unsupported workflow schema at: {path}")
        return payload

    def _save_locked(self, workflow: dict[str, Any]) -> None:
        path = self._workflow_path(workflow["session_id"], workflow["workflow_id"])
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix(f".{uuid4().hex}.tmp")
        temporary.write_text(
            json.dumps(workflow, indent=2, ensure_ascii=False, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        os.replace(temporary, path)
        if self._started:
            self._notify_task_flow_locked(workflow)

    def _notify_task_flow_locked(self, workflow: dict[str, Any]) -> None:
        definition = workflow["definition"]
        node_runs = workflow["run"]["nodes"]
        ordered_nodes = sorted(
            definition["nodes"].values(),
            key=lambda node: (int(node["rank"]), str(node["node_id"])),
        )
        snapshot = ModuleTaskFlowSnapshot(
            session_id=str(workflow["session_id"]),
            flow_id=str(workflow["workflow_id"]),
            name=str(definition["title"]),
            status=str(workflow["run"]["status"]),
            revision=int(workflow["revision"]),
            nodes=tuple(
                ModuleTaskFlowNode(
                    node_id=str(node["node_id"]),
                    name=str(node["title"]),
                    status=str(node_runs[node["node_id"]]["status"]),
                )
                for node in ordered_nodes
            ),
        )
        for listener in tuple(self._task_flow_listeners):
            try:
                listener(snapshot)
            except Exception:  # noqa: BLE001 - UI publication cannot break persistence
                continue

    def _active_id_locked(self, session_id: str) -> str | None:
        value = self._read_index_locked(session_id).get("active_workflow_id")
        return str(value) if isinstance(value, str) and value else None

    def _read_index_locked(self, session_id: str) -> dict[str, Any]:
        path = self._session_root(session_id) / "index.json"
        if not path.is_file():
            return {"session_id": session_id, "active_workflow_id": None}
        payload = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(payload, dict) or payload.get("session_id") != session_id:
            raise WorkflowValidationError("Invalid workflow session index.")
        return payload

    def _write_index_locked(self, session_id: str, workflow_id: str | None) -> None:
        root = self._session_root(session_id)
        root.mkdir(parents=True, exist_ok=True)
        path = root / "index.json"
        temporary = path.with_suffix(f".{uuid4().hex}.tmp")
        temporary.write_text(
            json.dumps(
                {"session_id": session_id, "active_workflow_id": workflow_id},
                indent=2,
                sort_keys=True,
            )
            + "\n",
            encoding="utf-8",
        )
        os.replace(temporary, path)


def _positive_int(value: object, label: str) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError) as exc:
        raise WorkflowValidationError(f"workflow {label} must be an integer.") from exc
    if parsed < 1:
        raise WorkflowValidationError(f"workflow {label} must be at least 1.")
    return parsed
