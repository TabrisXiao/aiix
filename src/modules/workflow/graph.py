"""Pure validation and mutation rules for workflow graphs."""

from __future__ import annotations

from copy import deepcopy
import re
from typing import Any


NODE_ID_PATTERN = re.compile(r"^[a-z][a-z0-9_]*$")
NODE_KINDS = frozenset({"task", "verification", "human_gate"})
ADVANCE_MODES = frozenset({"automatic", "review_each_node"})
FAILURE_POLICIES = frozenset({"pause", "continue"})
PATCH_OPERATIONS = frozenset(
    {
        "add_node",
        "update_node",
        "remove_node",
        "set_dependencies",
        "set_terminal",
        "update_workflow",
    }
)


class WorkflowValidationError(ValueError):
    """Report an invalid graph or graph mutation."""


def normalize_definition(
    *,
    title: object,
    goal: object,
    terminal_node_id: object,
    nodes: object,
    advance_mode: object = "automatic",
    failure_policy: object = "pause",
    max_nodes: int = 100,
) -> dict[str, Any]:
    """Validate and normalize one complete workflow definition."""

    normalized_title = _required_text(title, "title", limit=200)
    normalized_goal = _required_text(goal, "goal", limit=8000)
    terminal = _node_id(terminal_node_id, "terminal_node_id")
    mode = str(advance_mode or "automatic")
    policy = str(failure_policy or "pause")
    if mode not in ADVANCE_MODES:
        raise WorkflowValidationError(
            "advance_mode must be 'automatic' or 'review_each_node'."
        )
    if policy not in FAILURE_POLICIES:
        raise WorkflowValidationError("failure_policy must be 'pause' or 'continue'.")
    normalized_nodes = normalize_nodes(nodes, max_nodes=max_nodes)
    definition = {
        "title": normalized_title,
        "goal": normalized_goal,
        "terminal_node_id": terminal,
        "advance_mode": mode,
        "failure_policy": policy,
        "nodes": normalized_nodes,
    }
    validate_graph(definition, max_nodes=max_nodes)
    return definition


def normalize_nodes(nodes: object, *, max_nodes: int) -> dict[str, dict[str, Any]]:
    """Return a stable node mapping from a model-facing node array."""

    if not isinstance(nodes, list) or not nodes:
        raise WorkflowValidationError("nodes must be a non-empty array.")
    if len(nodes) > max_nodes:
        raise WorkflowValidationError(f"A workflow may contain at most {max_nodes} nodes.")
    normalized: dict[str, dict[str, Any]] = {}
    for index, raw_node in enumerate(nodes):
        if not isinstance(raw_node, dict):
            raise WorkflowValidationError(f"nodes[{index}] must be an object.")
        node = normalize_node(raw_node)
        node_id = node["node_id"]
        if node_id in normalized:
            raise WorkflowValidationError(f"Duplicate workflow node ID: {node_id}")
        normalized[node_id] = node
    return normalized


def normalize_node(raw_node: dict[str, Any]) -> dict[str, Any]:
    """Validate the editable fields for one node."""

    node_id = _node_id(raw_node.get("node_id"), "node_id")
    kind = str(raw_node.get("kind") or "task")
    if kind not in NODE_KINDS:
        raise WorkflowValidationError(
            f"Node '{node_id}' kind must be task, verification, or human_gate."
        )
    raw_criteria = raw_node.get("acceptance_criteria")
    if not isinstance(raw_criteria, list) or not raw_criteria:
        raise WorkflowValidationError(
            f"Node '{node_id}' requires at least one acceptance criterion."
        )
    criteria = [
        _required_text(item, f"{node_id}.acceptance_criteria", limit=2000)
        for item in raw_criteria
    ]
    if len(criteria) > 50:
        raise WorkflowValidationError(
            f"Node '{node_id}' may contain at most 50 acceptance criteria."
        )
    raw_dependencies = raw_node.get("depends_on", [])
    if not isinstance(raw_dependencies, list):
        raise WorkflowValidationError(f"Node '{node_id}' depends_on must be an array.")
    dependencies = [
        _node_id(item, f"{node_id}.depends_on") for item in raw_dependencies
    ]
    if len(dependencies) != len(set(dependencies)):
        raise WorkflowValidationError(f"Node '{node_id}' has duplicate dependencies.")
    try:
        rank = int(raw_node.get("rank", 0))
    except (TypeError, ValueError) as exc:
        raise WorkflowValidationError(f"Node '{node_id}' rank must be an integer.") from exc
    return {
        "node_id": node_id,
        "title": _required_text(raw_node.get("title"), f"{node_id}.title", limit=200),
        "objective": _required_text(
            raw_node.get("objective"), f"{node_id}.objective", limit=8000
        ),
        "acceptance_criteria": criteria,
        "depends_on": dependencies,
        "kind": kind,
        "rank": rank,
        "instructions": _optional_text(
            raw_node.get("instructions", ""), f"{node_id}.instructions", limit=8000
        ),
    }


def validate_graph(definition: dict[str, Any], *, max_nodes: int) -> None:
    """Enforce graph-wide dependency, cycle, and terminal coverage invariants."""

    nodes = definition.get("nodes")
    if not isinstance(nodes, dict) or not nodes:
        raise WorkflowValidationError("A workflow requires at least one node.")
    if len(nodes) > max_nodes:
        raise WorkflowValidationError(f"A workflow may contain at most {max_nodes} nodes.")
    terminal = definition.get("terminal_node_id")
    if terminal not in nodes:
        raise WorkflowValidationError("terminal_node_id must reference an existing node.")
    for node_id, node in nodes.items():
        dependencies = node.get("depends_on", [])
        if node_id in dependencies:
            raise WorkflowValidationError(f"Node '{node_id}' cannot depend on itself.")
        missing = [dependency for dependency in dependencies if dependency not in nodes]
        if missing:
            raise WorkflowValidationError(
                f"Node '{node_id}' references missing dependencies: {', '.join(missing)}"
            )

    visited: set[str] = set()
    visiting: set[str] = set()

    def visit(node_id: str) -> None:
        if node_id in visited:
            return
        if node_id in visiting:
            raise WorkflowValidationError(f"Workflow dependency cycle includes '{node_id}'.")
        visiting.add(node_id)
        for dependency in nodes[node_id]["depends_on"]:
            visit(dependency)
        visiting.remove(node_id)
        visited.add(node_id)

    for node_id in nodes:
        visit(node_id)

    required_by_terminal: set[str] = set()

    def collect(node_id: str) -> None:
        if node_id in required_by_terminal:
            return
        required_by_terminal.add(node_id)
        for dependency in nodes[node_id]["depends_on"]:
            collect(dependency)

    collect(str(terminal))
    orphaned = sorted(set(nodes) - required_by_terminal)
    if orphaned:
        raise WorkflowValidationError(
            "Every node must contribute to the terminal node; disconnected nodes: "
            + ", ".join(orphaned)
        )


def apply_patch_operations(
    definition: dict[str, Any],
    node_runs: dict[str, dict[str, Any]],
    retired_node_ids: list[str],
    operations: object,
    *,
    max_nodes: int,
) -> tuple[dict[str, Any], list[str]]:
    """Apply typed patch operations to a copy and validate the final graph."""

    if not isinstance(operations, list) or not operations:
        raise WorkflowValidationError("operations must be a non-empty array.")
    if len(operations) > 100:
        raise WorkflowValidationError("A patch may contain at most 100 operations.")
    updated = deepcopy(definition)
    retired = list(retired_node_ids)
    nodes: dict[str, dict[str, Any]] = updated["nodes"]

    for index, raw_operation in enumerate(operations):
        if not isinstance(raw_operation, dict):
            raise WorkflowValidationError(f"operations[{index}] must be an object.")
        operation = str(raw_operation.get("op") or "")
        if operation not in PATCH_OPERATIONS:
            raise WorkflowValidationError(f"Unknown workflow patch operation: {operation}")

        if operation == "add_node":
            raw_node = raw_operation.get("node")
            if not isinstance(raw_node, dict):
                raise WorkflowValidationError("add_node requires a node object.")
            node = normalize_node(raw_node)
            node_id = node["node_id"]
            if node_id in nodes or node_id in retired:
                raise WorkflowValidationError(f"Workflow node ID cannot be reused: {node_id}")
            nodes[node_id] = node
            node_runs[node_id] = new_node_run()
            continue

        if operation == "update_workflow":
            if "title" in raw_operation:
                updated["title"] = _required_text(
                    raw_operation["title"], "title", limit=200
                )
            if "goal" in raw_operation:
                updated["goal"] = _required_text(raw_operation["goal"], "goal", limit=8000)
            if "advance_mode" in raw_operation:
                mode = str(raw_operation["advance_mode"])
                if mode not in ADVANCE_MODES:
                    raise WorkflowValidationError("Invalid advance_mode.")
                updated["advance_mode"] = mode
            if "failure_policy" in raw_operation:
                policy = str(raw_operation["failure_policy"])
                if policy not in FAILURE_POLICIES:
                    raise WorkflowValidationError("Invalid failure_policy.")
                updated["failure_policy"] = policy
            continue

        node_id = _node_id(raw_operation.get("node_id"), "node_id")
        if node_id not in nodes:
            raise WorkflowValidationError(f"Unknown workflow node: {node_id}")
        status = str(node_runs.get(node_id, {}).get("status") or "pending")

        if operation == "remove_node":
            _require_editable(node_id, status)
            if node_id == updated["terminal_node_id"]:
                raise WorkflowValidationError(
                    "Set a new terminal node before removing the current terminal node."
                )
            del nodes[node_id]
            node_runs.pop(node_id, None)
            retired.append(node_id)
            continue

        if operation == "set_terminal":
            _require_editable(node_id, status)
            updated["terminal_node_id"] = node_id
            continue

        _require_editable(node_id, status)
        if operation == "set_dependencies":
            dependencies = raw_operation.get("depends_on")
            if not isinstance(dependencies, list):
                raise WorkflowValidationError("set_dependencies requires depends_on.")
            normalized_dependencies = [
                _node_id(item, f"{node_id}.depends_on") for item in dependencies
            ]
            if len(normalized_dependencies) != len(set(normalized_dependencies)):
                raise WorkflowValidationError(f"Node '{node_id}' has duplicate dependencies.")
            nodes[node_id]["depends_on"] = normalized_dependencies
            continue

        changes = raw_operation.get("changes")
        if not isinstance(changes, dict) or not changes:
            raise WorkflowValidationError("update_node requires a non-empty changes object.")
        forbidden = set(changes) - {
            "title",
            "objective",
            "acceptance_criteria",
            "kind",
            "rank",
            "instructions",
        }
        if forbidden:
            raise WorkflowValidationError(
                "update_node contains unsupported fields: " + ", ".join(sorted(forbidden))
            )
        candidate = dict(nodes[node_id])
        candidate.update(changes)
        nodes[node_id] = normalize_node(candidate)

    validate_graph(updated, max_nodes=max_nodes)
    return updated, retired


def new_node_run() -> dict[str, Any]:
    """Return the durable execution state for an unstarted node."""

    return {
        "status": "pending",
        "attempt": 0,
        "attempt_id": None,
        "definition_revision": None,
        "started_at": None,
        "finished_at": None,
        "summary": "",
        "criteria": [],
        "evidence": [],
        "error": None,
    }


def ready_node_ids(workflow: dict[str, Any]) -> list[str]:
    """Return pending nodes whose dependencies have all succeeded."""

    nodes = workflow["definition"]["nodes"]
    runs = workflow["run"]["nodes"]
    ready = [
        node_id
        for node_id, node in nodes.items()
        if runs[node_id]["status"] == "pending"
        and all(runs[dependency]["status"] == "succeeded" for dependency in node["depends_on"])
    ]
    return sorted(ready, key=lambda item: (int(nodes[item]["rank"]), item))


def _require_editable(node_id: str, status: str) -> None:
    if status != "pending":
        raise WorkflowValidationError(
            f"Node '{node_id}' cannot be edited while its status is '{status}'."
        )


def _node_id(value: object, label: str) -> str:
    node_id = str(value or "").strip()
    if not NODE_ID_PATTERN.fullmatch(node_id):
        raise WorkflowValidationError(
            f"{label} must start with a lowercase letter and contain only "
            "lowercase letters, numbers, and '_'."
        )
    if len(node_id) > 100:
        raise WorkflowValidationError(f"{label} may contain at most 100 characters.")
    return node_id


def _required_text(value: object, label: str, *, limit: int) -> str:
    text = str(value or "").strip()
    if not text:
        raise WorkflowValidationError(f"{label} must be a non-empty string.")
    if len(text) > limit:
        raise WorkflowValidationError(f"{label} may contain at most {limit} characters.")
    return text


def _optional_text(value: object, label: str, *, limit: int) -> str:
    text = str(value or "").strip()
    if len(text) > limit:
        raise WorkflowValidationError(f"{label} may contain at most {limit} characters.")
    return text
