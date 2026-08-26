"""Agent-facing projections of durable workflow state."""

from __future__ import annotations

from typing import Any

from aiix.domain.inference import InstructionBlock

from .store import WorkflowNotFoundError, WorkflowStore


def contribute_workflow_context(store: WorkflowStore, request: Any) -> tuple[InstructionBlock, ...]:
    """Inject the active workflow into main-agent canonical context."""

    if request.origin.parent_runtime_id is not None:
        return ()
    try:
        workflow = store.get(request.origin.session_id)
    except WorkflowNotFoundError:
        return ()
    status = workflow["run"]["status"]
    if status in {"cancelled"}:
        return ()
    return (
        InstructionBlock(
            kind="module_workflow",
            source="module:workflow",
            content=render_context(workflow),
        ),
    )


def render_context(workflow: dict[str, Any]) -> str:
    """Render a compact guardrail block without replacing structured storage."""

    definition = workflow["definition"]
    run = workflow["run"]
    lines = [
        f"WORKFLOW {workflow['workflow_id']}, REVISION {workflow['revision']}",
        f"Status: {run['status']}",
        f"Goal: {definition['goal']}",
    ]
    current_id = run.get("current_node_id")
    if current_id:
        node = definition["nodes"][current_id]
        node_run = run["nodes"][current_id]
        lines.extend(
            [
                "",
                f"CURRENT NODE: {current_id}",
                f"Attempt: {node_run.get('attempt_id') or 'human review'}",
                f"Objective: {node['objective']}",
                "Acceptance criteria:",
                *[f"- {item}" for item in node["acceptance_criteria"]],
            ]
        )
        if node["instructions"]:
            lines.extend(["Instructions:", node["instructions"]])
        completed_dependencies = [
            dependency
            for dependency in node["depends_on"]
            if run["nodes"][dependency]["status"] == "succeeded"
        ]
        if completed_dependencies:
            lines.append("Completed dependencies:")
            lines.extend(
                f"- {dependency}: {run['nodes'][dependency]['summary']}"
                for dependency in completed_dependencies
            )
        if node["kind"] != "human_gate":
            lines.extend(
                [
                    "",
                    "GUARDRAIL:",
                    "Work only on the current node. Do not begin downstream nodes.",
                    "When the node is finished, briefly summarize the result for the user, "
                    "then call workflow_complete_node with every acceptance criterion "
                    "and evidence.",
                ]
            )
    elif run.get("review_node_id"):
        lines.extend(
            [
                "",
                f"Awaiting supervisor review after node: {run['review_node_id']}",
                "Do not start another node until workflow_approve is called.",
            ]
        )
    else:
        lines.extend(
            [
                "",
                "No node is currently assigned. Use workflow_get for the full graph and "
                "the appropriate workflow control tool before doing project work.",
            ]
        )
    return "\n".join(lines)


def render_node_instruction(workflow: dict[str, Any], node_id: str) -> str:
    """Render the typed workflow-node assignment placed in the agent inbox."""

    definition = workflow["definition"]
    run = workflow["run"]
    node = definition["nodes"][node_id]
    node_run = run["nodes"][node_id]
    lines = [
        f"Execute workflow node '{node_id}' for workflow '{workflow['workflow_id']}'.",
        f"Workflow revision: {workflow['revision']}",
        f"Attempt ID: {node_run['attempt_id']}",
        f"Overall goal: {definition['goal']}",
        f"Node title: {node['title']}",
        f"Objective: {node['objective']}",
        "Acceptance criteria:",
        *[f"- {item}" for item in node["acceptance_criteria"]],
    ]
    if node["instructions"]:
        lines.extend(["Additional instructions:", node["instructions"]])
    lines.extend(
        [
            "Work only on this node and do not begin downstream nodes.",
            "When finished, briefly summarize the result for the user and call "
            "workflow_complete_node using the workflow ID, node ID, and attempt ID above.",
        ]
    )
    return "\n".join(lines)
