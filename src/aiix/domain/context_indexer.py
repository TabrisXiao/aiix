"""Index newly persisted transcript records into the agent's context graph.

This runs inside `SessionService._save_messages_locked`, the single writer that
already owns message persistence, so a job or delegation enters the graph in the
same atomic write as the exchange that started it (`docs/context-graph-design.md`
§7.1). It is pure: it reads records and mutates the graph it is handed, nothing
else.

What it recognises, all from shapes the runtime already persists:

- a committed `shell_command` call with `mode="job"` creates a `JobNode` whose id
  is the call's signature (a job's durable identity) and whose anchor is that call;
- `shell_job_*` calls naming a known job, the `Shell job started:` status notice,
  and the `Detached shell job completion:` update are *claimed* by that job; the
  completion also copies the outcome onto the node, because retention may delete
  the spool later (G8);
- a committed `start_subagent` call creates a `SubagentNode` keyed by the child's
  `runtime_id`, and the `Subagent completion:` update is claimed by it with the
  parsed outcome, and startup recovery's `Background work lost:` notice marks it
  `lost` (G10);
- a `yield_control` call that hands jobs to the parent records `handed_off_to`
  edges in the child's graph; the handed job's completion later arrives in the
  parent, where it creates an anchorless job node (G5).

A claim is keyed by the claimed tool call's id or the claimed message's id. A poll
issued while a different topic is focused also gets a `references` edge from that
topic to the job, since the job stays in the topic that started it (G5).
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from typing import Any

from aiix.domain.context_graph import (
    ContextEdge,
    ContextGraph,
    JobNode,
    JobOutcome,
    SubagentNode,
    SubagentOutcome,
    TopicNode,
)

JOB_START_TOOL = "shell_command"
JOB_CONTROL_TOOLS = frozenset(
    {"shell_job_status", "shell_job_wait", "shell_job_read", "shell_job_cancel"}
)
DELEGATE_TOOL = "start_subagent"
YIELD_TOOL = "yield_control"
JOB_STARTED_PREFIX = "Shell job started:"
JOB_COMPLETION_PREFIX = "Detached shell job completion:"
SUBAGENT_COMPLETION_PREFIX = "Subagent completion:"
# Startup recovery's notice for a subagent whose process died (G10).
SUBAGENT_LOST_PREFIX = "Background work lost:"

_JOB_STATUS = {
    "queued": "running",
    "running": "running",
    "succeeded": "completed",
    "failed": "failed",
    "cancelled": "cancelled",
    "lost": "lost",
}
_SUBAGENT_STATUS = frozenset(
    {"completed", "yielded", "iteration_limit", "failed", "interrupted", "lost"}
)
_TAIL_LIMIT = 2000
_COMMAND_LIMIT = 500
_TITLE_LIMIT = 60
_ABSTRACT_LIMIT = 240


def _arguments(call: Mapping[str, Any]) -> dict[str, Any]:
    raw = call.get("arguments")
    return dict(raw) if isinstance(raw, Mapping) else {}


def _call_id(call: Mapping[str, Any]) -> str:
    raw_sys = call.get("sys")
    return str(raw_sys.get("info_id") or "") if isinstance(raw_sys, Mapping) else ""


def _json_after(content: str, prefix: str) -> dict[str, Any] | None:
    """Parse the JSON body that follows a known notice prefix."""

    body = content[len(prefix) :].strip()
    try:
        parsed = json.loads(body)
    except (TypeError, ValueError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _tool_result(content: str) -> dict[str, Any] | None:
    try:
        parsed = json.loads(content)
    except (TypeError, ValueError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _succeeded(result: Mapping[str, Any] | None) -> bool:
    if result is None:
        return False
    if result.get("error"):
        return False
    return bool(result.get("success", True))


def job_title(name: Any, command: str) -> str:
    """Return a job's display name: its `name` argument, else its command's head."""

    if isinstance(name, str) and name.strip():
        return name.strip()[:_TITLE_LIMIT]
    head = command.strip().splitlines()[0] if command.strip() else "job"
    return head[:_TITLE_LIMIT]


def _home_topic(graph: ContextGraph) -> TopicNode | None:
    """Return the topic new job and subagent nodes are placed under."""

    focus = graph.focus_node()
    if focus is not None:
        return focus
    topics = graph.topics()
    return max(topics, key=lambda node: node.updated_at) if topics else None


def _reference(graph: ContextGraph, node_id: str, at: str) -> None:
    """Link the focused topic to a node that lives in another topic."""

    focus = graph.focus_node()
    node = graph.nodes.get(node_id)
    if focus is None or node is None or node.container_id == focus.node_id:
        return
    if graph.edge(focus.node_id, node_id, "references") is None:
        graph.edges.append(
            ContextEdge(focus.node_id, node_id, "references", updated_at=at)
        )


def index_records(
    graph: ContextGraph,
    transcript: Iterable[Any],
    records: Iterable[Any],
    *,
    at: str,
    parent_runtime_id: str | None = None,
) -> bool:
    """Fold `records` (just appended to `transcript`) into `graph`.

    Returns whether the graph changed. Unrecognised records are ignored, so a
    format this indexer does not know degrades to an unindexed exchange rather than
    a failed save.
    """

    calls: dict[str, Mapping[str, Any]] = {}
    for message in transcript:
        for call in getattr(message, "tool_calls", ()) or ():
            if isinstance(call, Mapping) and _call_id(call):
                calls[_call_id(call)] = call

    changed = False
    for record in records:
        if record.role == "agent":
            for call in record.tool_calls or ():
                if isinstance(call, Mapping):
                    changed |= _index_call(graph, call, at=at, parent_runtime_id=parent_runtime_id)
            continue
        if record.kind == "tool_result":
            call = calls.get(str(record.sys.parent_id or ""))
            if call is not None:
                changed |= _index_result(graph, record, call, at=at)
            continue
        content = record.content or ""
        if record.origin == "tool" and content.startswith(JOB_STARTED_PREFIX):
            payload = _json_after(content, JOB_STARTED_PREFIX)
            signature = str((payload or {}).get("signature") or "")
            if isinstance(graph.nodes.get(signature), JobNode):
                graph.claims[record.sys.info_id] = signature
                changed = True
        elif record.origin == "tool" and content.startswith(JOB_COMPLETION_PREFIX):
            payload = _json_after(content, JOB_COMPLETION_PREFIX)
            if payload is not None:
                changed |= _index_job_completion(graph, record, payload, at=at)
        elif record.origin == "subagent" and content.startswith(SUBAGENT_COMPLETION_PREFIX):
            payload = _json_after(content, SUBAGENT_COMPLETION_PREFIX)
            if payload is not None:
                changed |= _index_subagent_completion(graph, record, payload, at=at)
        elif record.origin == "subagent" and content.startswith(SUBAGENT_LOST_PREFIX):
            payload = _json_after(content, SUBAGENT_LOST_PREFIX)
            if payload is not None:
                changed |= _index_subagent_completion(graph, record, payload, at=at)
    return changed


def _index_call(
    graph: ContextGraph,
    call: Mapping[str, Any],
    *,
    at: str,
    parent_runtime_id: str | None,
) -> bool:
    name = str(call.get("name") or "")
    arguments = _arguments(call)
    call_id = _call_id(call)
    if name in JOB_CONTROL_TOOLS:
        signature = str(arguments.get("signature") or "")
        if call_id and isinstance(graph.nodes.get(signature), JobNode):
            graph.claims[call_id] = signature
            _reference(graph, signature, at)
            return True
        return False
    if name == YIELD_TOOL and parent_runtime_id:
        changed = False
        for raw in arguments.get("handoff_job_signatures") or ():
            signature = str(raw)
            if not isinstance(graph.nodes.get(signature), JobNode):
                continue
            if graph.edge(signature, parent_runtime_id, "handed_off_to") is None:
                graph.edges.append(
                    ContextEdge(signature, parent_runtime_id, "handed_off_to", updated_at=at)
                )
                changed = True
        return changed
    return False


def _index_result(
    graph: ContextGraph,
    record: Any,
    call: Mapping[str, Any],
    *,
    at: str,
) -> bool:
    name = str(call.get("name") or "")
    arguments = _arguments(call)
    call_id = _call_id(call)
    result = _tool_result(record.content or "")
    if not _succeeded(result) or not call_id:
        return False
    home = _home_topic(graph)
    if home is None:
        return False
    if name == JOB_START_TOOL and str(arguments.get("mode") or "").lower() == "job":
        if call_id in graph.nodes:
            return False
        command = str(arguments.get("command") or "")
        graph.nodes[call_id] = JobNode(
            node_id=call_id,
            title=job_title(arguments.get("name"), command),
            abstract=command.strip()[:_ABSTRACT_LIMIT],
            status="running",
            created_at=at,
            updated_at=at,
            container_id=home.node_id,
            command=command[:_COMMAND_LIMIT],
            anchor_info_id=call_id,
        )
        return True
    if name == DELEGATE_TOOL:
        output = result.get("output") if isinstance(result, Mapping) else None
        runtime_id = str((output or {}).get("runtime_id") or "") if isinstance(output, Mapping) else ""
        if not runtime_id or runtime_id in graph.nodes:
            return False
        graph.nodes[runtime_id] = SubagentNode(
            node_id=runtime_id,
            title=str(arguments.get("task_name") or (output or {}).get("task_name") or runtime_id)[
                :_TITLE_LIMIT
            ],
            abstract=str(arguments.get("task") or "").strip()[:_ABSTRACT_LIMIT],
            status="running",
            created_at=at,
            updated_at=at,
            container_id=home.node_id,
            anchor_info_id=call_id,
            agent_area=str((output or {}).get("subagent_area") or arguments.get("area") or ""),
        )
        return True
    return False


def _index_job_completion(
    graph: ContextGraph,
    record: Any,
    payload: Mapping[str, Any],
    *,
    at: str,
) -> bool:
    signature = str(payload.get("signature") or "")
    if not signature:
        return False
    node = graph.nodes.get(signature)
    if node is None:
        # A job handed over by a subagent completes here without ever having been
        # started here: it has no anchor in this transcript.
        home = _home_topic(graph)
        if home is None or signature in graph.nodes:
            return False
        node = JobNode(
            node_id=signature,
            title=f"job {signature}"[:_TITLE_LIMIT],
            abstract="",
            status="running",
            created_at=at,
            updated_at=at,
            container_id=home.node_id,
        )
        graph.nodes[signature] = node
    if not isinstance(node, JobNode):
        return False
    node.status = _JOB_STATUS.get(str(payload.get("status") or ""), "failed")
    node.outcome = JobOutcome(
        error=str(payload.get("error") or "") or None,
        stdout_tail=str(payload.get("stdout_tail") or "")[-_TAIL_LIMIT:],
        stderr_tail=str(payload.get("stderr_tail") or "")[-_TAIL_LIMIT:],
        finished_at=str(payload.get("updated_at") or "") or at,
    )
    node.updated_at = at
    graph.claims[record.sys.info_id] = signature
    _reference(graph, signature, at)
    return True


def _index_subagent_completion(
    graph: ContextGraph,
    record: Any,
    payload: Mapping[str, Any],
    *,
    at: str,
) -> bool:
    runtime_id = str(payload.get("runtime_id") or "")
    node = graph.nodes.get(runtime_id)
    if not isinstance(node, SubagentNode):
        return False
    raw_status = str(payload.get("result") or "")
    node.status = raw_status if raw_status in _SUBAGENT_STATUS else "completed"
    content = str(payload.get("content") or "")
    node.outcome = SubagentOutcome(
        result=content,
        critical_steps=[str(item) for item in payload.get("critical_steps") or ()],
        references=[str(item) for item in payload.get("references") or ()],
        yield_summary=content if node.status == "yielded" else None,
    )
    node.updated_at = at
    graph.claims[record.sys.info_id] = runtime_id
    _reference(graph, runtime_id, at)
    return True
