"""Serial event-driven driver runtime for workflow node admission."""

from __future__ import annotations

from enum import Enum
from typing import Any

from aiix.orchestration.ports import PORT_ACCEPTED, build_package, read_package
from aiix.runtime.runtime_modules import AgentRuntimeModule

from .context import render_node_instruction
from .store import WorkflowStore


class WorkflowDriverRuntime:
    """Advance one durable workflow while executing no project work itself."""

    class PortDataType(str, Enum):
        START = "workflow.driver.start"
        NODE_RESULT = "workflow.driver.node_result"
        ADVANCE = "workflow.driver.advance"
        PAUSE = "workflow.driver.pause"
        CANCEL = "workflow.driver.cancel"

    def __init__(self, store: WorkflowStore) -> None:
        self.store = store

    def run(self, context: Any, package: Any) -> dict[str, Any]:
        data_type, data = read_package(package)
        session_id = _required(data, "session_id")
        workflow_id = _required(data, "workflow_id")
        actor = str(data.get("actor") or "system")

        if data_type is self.PortDataType.START:
            workflow = self.store.start_driver(
                session_id,
                workflow_id,
                driver_runtime_id=context.runtime_id,
                agent_runtime_id=_required(data, "agent_runtime_id"),
                resume=bool(data.get("resume")),
                actor=actor,
            )
            return self._advance(context, workflow)
        if data_type in {self.PortDataType.NODE_RESULT, self.PortDataType.ADVANCE}:
            return self._advance(context, self.store.get(session_id, workflow_id))
        if data_type is self.PortDataType.PAUSE:
            workflow = self.store.pause(session_id, workflow_id, actor=actor)
            return {"action": "paused", "workflow": self.store.summary(workflow)}
        if data_type is self.PortDataType.CANCEL:
            workflow = self.store.cancel(session_id, workflow_id, actor=actor)
            return {"action": "cancelled", "workflow": self.store.summary(workflow)}
        raise NotImplementedError(f"Unsupported workflow driver package: {data_type}")

    def cancel(self, context: Any, reason: str) -> None:
        context.cancellation.cancel()

    def _advance(self, context: Any, workflow: dict[str, Any]) -> dict[str, Any]:
        session_id = workflow["session_id"]
        workflow_id = workflow["workflow_id"]
        claimed = self.store.claim_next_node(session_id, workflow_id)
        if claimed["action"] != "dispatch":
            return {
                "action": claimed["action"],
                "workflow": self.store.summary(claimed["workflow"]),
            }

        current = claimed["workflow"]
        node = claimed["node"]
        node_run = claimed["node_run"]
        agent_runtime_id = str(current["run"].get("agent_runtime_id") or "")
        attempt_id = str(node_run["attempt_id"])
        outcome = context.conduit.get_port(agent_runtime_id).send(
            build_package(
                AgentRuntimeModule.PortDataType.SESSION_INPUT,
                signature=attempt_id,
                content=render_node_instruction(current, node["node_id"]),
                role="user",
                origin="workflow",
                info_id=f"info_workflow_{attempt_id}",
            )
        )
        if outcome != PORT_ACCEPTED:
            error = f"Agent runtime did not admit workflow node: {outcome}"
            self.store.release_claim(
                session_id,
                workflow_id,
                node["node_id"],
                attempt_id,
                error,
            )
            return {"action": "paused", "error": error}
        return {
            "action": "dispatched",
            "workflow_id": workflow_id,
            "node_id": node["node_id"],
            "attempt_id": attempt_id,
            "agent_runtime_id": agent_runtime_id,
        }


def _required(data: dict[str, Any], key: str) -> str:
    value = data.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"Workflow driver package requires '{key}'.")
    return value.strip()
