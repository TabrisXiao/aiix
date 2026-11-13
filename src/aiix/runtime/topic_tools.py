"""Agent-facing topic tools (§8).

These are ordinary `ToolDefinition`s executed through the existing inversion path
— agent → `RuntimeToolGateway` → the shared `ShellExecutionRuntime` → the handler
here. Nothing about topic tools reaches the model as a route: the definition
selects the runtime, as it does for every other tool.

`topic_close` and `topic_return` must take effect at a *committed* tool boundary:
the assistant tool-call and its result belong to the topic being closed, complete
and adjacent, before the graph moves (§8.3, `T3`). A handler runs *before* the
runtime persists that batch, so the mutating handlers do not mutate. They validate
their arguments and return a `topic_transition` marker; `TopicAgentRuntime` applies
it immediately after `save_messages` and rebuilds the thread.

An interface-originated direct call has no engine to defer to — it is identified by
`command_call_id`, which only such calls carry — so those apply inline instead.
"""

from __future__ import annotations

from typing import Any, Callable

from aiix.domain.context_graph import ContextGraph, JobNode, SubagentNode
from aiix.domain.topics import TopicSummary
from aiix.orchestration.topic_service import TopicService
from aiix.runtime.topic_context import TOPIC_FRAME_MARKER
from aiix.runtime.tool_registry import ToolDefinition, ToolExecutionContext, ToolResult

_SUMMARY_SCHEMA: dict[str, object] = {
    "type": "object",
    "properties": {
        "goal": {"type": "string"},
        "approach": {"type": "string"},
        "results": {"type": "string"},
    },
    "required": ["goal", "approach", "results"],
}

_CANDIDATE_SCHEMA: dict[str, object] = {
    "type": "array",
    "items": {
        "type": "object",
        "properties": {
            "content": {"type": "string"},
            "kind": {
                "type": "string",
                "enum": ["preference", "behavior", "fact"],
            },
        },
        "required": ["content", "kind"],
    },
}

CONTEXT_EXPAND_DEFINITION = ToolDefinition(
    name="context_expand",
    description=(
        "Retrieve one folded context node by its id: for a topic, its summary and, "
        "when it has one, its full thread. Use it only when the current work "
        "actually needs that node's detail; the index line is usually enough."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "node_id": {"type": "string"},
            "reason": {"type": "string"},
        },
        "required": ["node_id", "reason"],
    },
    concurrency_class="parallel",
)

TOPIC_CLOSE_DEFINITION = ToolDefinition(
    name="topic_close",
    description=(
        "Fold the current topic with a summary you write, and start a fresh one. "
        "Call it when the current line of work has reached its conclusion."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "summary": _SUMMARY_SCHEMA,
            "completion": {"type": "string", "enum": ["in_progress", "done"]},
            "exclusion_note": {"type": "string"},
            "candidate_memories": _CANDIDATE_SCHEMA,
        },
        "required": ["summary"],
    },
    argument_defaults={"completion": "done"},
    concurrency_class="parallel",
)

TOPIC_RETURN_DEFINITION = ToolDefinition(
    name="topic_return",
    description=(
        "Fold the current topic and resume an earlier one, restoring its full "
        "thread. Use it to refocus mid-work on a topic you set aside."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "topic_id": {"type": "string"},
            "summary": _SUMMARY_SCHEMA,
        },
        "required": ["topic_id"],
    },
    concurrency_class="parallel",
)


def _session_id(context: ToolExecutionContext, tool_name: str) -> str:
    """Read the owning session from the execution context, or fail clearly."""

    session_id = (context.session_id or "").strip()
    if not session_id:
        raise ValueError(f"{tool_name} requires an owning session.")
    return session_id


def _summary_from(payload: dict[str, Any]) -> TopicSummary | None:
    """Build a three-part summary from agent-authored tool arguments."""

    raw = payload.get("summary")
    if not isinstance(raw, dict):
        return None
    goal = str(raw.get("goal", "")).strip()
    approach = str(raw.get("approach", "")).strip()
    results = str(raw.get("results", "")).strip()
    if not (goal or approach or results):
        return None
    return TopicSummary(goal=goal, approach=approach, results=results)


def _candidates(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Normalize agent-supplied candidate memories."""

    raw = payload.get("candidate_memories")
    if not isinstance(raw, list):
        return []
    return [
        {
            "content": str(item.get("content", "")).strip(),
            "kind": str(item.get("kind", "fact")).strip() or "fact",
        }
        for item in raw
        if isinstance(item, dict) and str(item.get("content", "")).strip()
    ]


class TopicTools:
    """Bind the context graph to the three agent-facing tool handlers."""

    def __init__(self, topic_service: TopicService) -> None:
        """Store the graph service the handlers operate through."""

        self._topics = topic_service

    def _caller_graph(
        self,
        session_id: str,
        context: ToolExecutionContext,
    ) -> tuple[Any, ContextGraph | None]:
        """Return the session and the *calling* agent's own context graph."""

        session = self._topics.get_session(session_id)
        runtime_id = context.source_runtime_id or session.main_runtime_id
        agent = session.agents.get(runtime_id) or session.agents[session.main_runtime_id]
        return session, agent.context_graph

    def _transition_refusal(
        self,
        tool_name: str,
        session_id: str,
        context: ToolExecutionContext,
    ) -> ToolResult | None:
        """Refuse a topic transition outside a topic-engine session's main agent.

        Every agent has a graph with a topic now; under the degenerate policy that
        topic is `top_root`, which must never fold (D6).
        """

        if not self._topics.is_topic_session(session_id):
            return ToolResult(
                tool_name=tool_name,
                success=False,
                error=f"{tool_name} is available only in topic context engine sessions.",
            )
        session = self._topics.get_session(session_id)
        source = context.source_runtime_id
        if source and source != session.main_runtime_id and context.command_call_id is None:
            return ToolResult(
                tool_name=tool_name,
                success=False,
                error=f"{tool_name} belongs to the main agent; subagents have no topics.",
            )
        return None

    # -- context_expand --------------------------------------------------------

    def expand(
        self,
        payload: dict[str, Any],
        context: ToolExecutionContext,
    ) -> ToolResult:
        """Return one folded node's detail (read-only), routed by its kind.

        Only topics expand today; job and subagent nodes join with their phases.
        """

        session_id = _session_id(context, "context_expand")
        topic_id = str(payload.get("node_id", "")).strip()
        reason = str(payload.get("reason", "")).strip()
        record, state = self._caller_graph(session_id, context)
        target = state.nodes.get(topic_id) if state is not None else None
        if target is None or target.node_id == state.root_id:
            return ToolResult(
                tool_name="context_expand",
                success=False,
                error=f"Unknown context node: {topic_id or '(missing)'}",
            )
        if isinstance(target, JobNode):
            return ToolResult(
                tool_name="context_expand",
                success=True,
                output=self._expand_job(state, target),
            )
        if isinstance(target, SubagentNode):
            return ToolResult(
                tool_name="context_expand",
                success=True,
                output=self._expand_subagent(record, state, target),
            )
        node = state.topic(topic_id)
        if node is None:
            return ToolResult(
                tool_name="context_expand",
                success=False,
                error=f"Context node '{topic_id}' is a {target.kind} node, "
                "which cannot be expanded.",
            )

        if record.main_context_graph() is state and self._topics.is_topic_session(session_id):
            self._topics.note_expansion(
                session_id,
                topic_id=topic_id,
                reason=reason,
                turn_signature=context.turn_signature,
            )
        output: dict[str, Any] = {
            "node_id": topic_id,
            "kind": node.kind,
            "title": node.title,
            "abstract": node.abstract,
            "status": node.status,
            "completion": node.completion,
            "summary": node.summary.to_dict(),
        }
        if node.exclusion_note:
            output["exclusion_note"] = node.exclusion_note
        children = [
            state.nodes[edge.source]
            for edge in state.edges
            if edge.structural
            and edge.target == topic_id
            and state.topic(edge.source) is not None
        ]
        if children:
            # A subdivision parent is an umbrella, not a giant thread: hand back its
            # children's index lines so the agent can expand the one it needs.
            output["subtopics"] = [
                {
                    "node_id": child.node_id,
                    "title": child.title,
                    "abstract": child.abstract,
                    "completion": child.completion,
                }
                for child in children
            ]
        else:
            output["thread"] = self._render_thread(record, topic_id)
        return ToolResult(tool_name="context_expand", success=True, output=output)

    @staticmethod
    def _expand_job(state: ContextGraph, node: JobNode) -> dict[str, Any]:
        """Return a job node's folded detail (§4.4).

        The node carries the outcome copied at completion, so this works after
        retention removed the spool; full logs stay behind `shell_job_read`.
        """

        output: dict[str, Any] = {
            "node_id": node.node_id,
            "kind": node.kind,
            "title": node.title,
            "command": node.command,
            "status": node.status,
            "container_id": node.container_id,
            "claimed_exchanges": len(state.claimed_by(node.node_id)),
            "logs": "read the full stdout/stderr with shell_job_read(signature)",
        }
        if node.outcome is not None:
            output["outcome"] = node.outcome.to_dict()
        handoffs = [
            edge.target
            for edge in state.edges
            if edge.source == node.node_id and edge.kind == "handed_off_to"
        ]
        if handoffs:
            output["handed_off_to"] = handoffs
        return output

    @staticmethod
    def _expand_subagent(record: Any, state: ContextGraph, node: SubagentNode) -> dict[str, Any]:
        """Return a delegation's folded detail and a glimpse of its inner graph."""

        output: dict[str, Any] = {
            "node_id": node.node_id,
            "kind": node.kind,
            "title": node.title,
            "task": node.abstract,
            "agent_area": node.agent_area,
            "status": node.status,
        }
        if node.outcome is not None:
            output["outcome"] = node.outcome.to_dict()
        child = record.agents.get(node.node_id)
        if child is not None:
            replies = [m for m in child.messages if m.role == "agent" and m.content.strip()]
            inner = child.context_graph
            output["inner"] = {
                "messages": len(child.messages),
                "jobs": [
                    {"node_id": job.node_id, "title": job.title, "status": job.status}
                    for job in (inner.nodes.values() if inner is not None else ())
                    if isinstance(job, JobNode)
                ],
                "last_reply": replies[-1].content.strip()[-1200:] if replies else "",
            }
        return output

    def _render_thread(self, record: Any, topic_id: str) -> list[dict[str, str]]:
        """Render one topic's thread tail-first, capped by its budget."""

        budget = self._topics.settings.expand_thread_budget_chars
        rendered: list[dict[str, str]] = []
        used = 0
        for message in reversed(self._topics.thread_records(record, topic_id)):
            body = message.content.strip()
            if used + len(body) > budget:
                break
            rendered.append(
                {
                    "info_id": message.sys.info_id,
                    "role": message.role,
                    "origin": message.origin,
                    "content": body,
                }
            )
            used += len(body)
        rendered.reverse()
        return rendered

    # -- topic_close -----------------------------------------------------------

    def close(
        self,
        payload: dict[str, Any],
        context: ToolExecutionContext,
    ) -> ToolResult:
        """Fold the ACTIVE topic with an agent-authored summary and open a new one."""

        session_id = _session_id(context, "topic_close")
        refusal = self._transition_refusal("topic_close", session_id, context)
        if refusal is not None:
            return refusal
        summary = _summary_from(payload)
        if summary is None:
            return ToolResult(
                tool_name="topic_close",
                success=False,
                error="topic_close requires a summary with goal, approach, and results.",
            )
        completion = str(payload.get("completion", "done")).strip()
        state = self._topics.get_state(session_id)
        if state is None or state.focus_node() is None:
            return ToolResult(
                tool_name="topic_close",
                success=False,
                error="This session has no active topic to close.",
            )
        previous_id = str(state.focus_id)
        marker = {
            "action": "close",
            "closed_topic_id": previous_id,
            "summary": {
                "goal": summary.goal,
                "approach": summary.approach,
                "results": summary.results,
            },
            "completion": completion if completion in {"in_progress", "done"} else "done",
            "exclusion_note": str(payload.get("exclusion_note", "")).strip() or None,
            "candidate_memories": _candidates(payload),
        }
        return self._staged(
            tool_name="topic_close",
            marker=marker,
            context=context,
            session_id=session_id,
            agent_payload={
                "tool_name": "topic_close",
                "success": True,
                "closed_topic_id": previous_id,
                "note": (
                    "This topic is folded. The next message starts a fresh topic; "
                    "its id is named in the TOPIC CONTEXT block."
                ),
            },
        )

    # -- topic_return ----------------------------------------------------------

    def resume(
        self,
        payload: dict[str, Any],
        context: ToolExecutionContext,
    ) -> ToolResult:
        """Fold the ACTIVE topic and reactivate the named one."""

        session_id = _session_id(context, "topic_return")
        refusal = self._transition_refusal("topic_return", session_id, context)
        if refusal is not None:
            return refusal
        topic_id = str(payload.get("topic_id", "")).strip()
        state = self._topics.get_state(session_id)
        if state is None or state.topic(topic_id) is None:
            return ToolResult(
                tool_name="topic_return",
                success=False,
                error=f"Unknown topic: {topic_id or '(missing)'}",
            )
        previous_id = state.focus_id
        summary = _summary_from(payload)
        marker = {
            "action": "return",
            "topic_id": topic_id,
            "closed_topic_id": previous_id,
            "summary": (
                {
                    "goal": summary.goal,
                    "approach": summary.approach,
                    "results": summary.results,
                }
                if summary is not None
                else None
            ),
        }
        return self._staged(
            tool_name="topic_return",
            marker=marker,
            context=context,
            session_id=session_id,
            agent_payload={
                "tool_name": "topic_return",
                "success": True,
                "closed_topic_id": previous_id,
                "active_topic_id": topic_id,
                "note": "That topic's full thread is restored for the next message.",
            },
        )

    # -- Applying a staged transition ------------------------------------------

    def _staged(
        self,
        *,
        tool_name: str,
        marker: dict[str, Any],
        context: ToolExecutionContext,
        session_id: str,
        agent_payload: dict[str, Any],
    ) -> ToolResult:
        """Return the staged transition, applying it inline for a direct call."""

        if context.command_call_id:
            self.apply_marker(
                session_id, marker, turn_signature=context.turn_signature
            )
        return ToolResult(
            tool_name=tool_name,
            success=True,
            output={TOPIC_FRAME_MARKER: marker},
            agent_payload=agent_payload,
        )

    def apply_marker(
        self,
        session_id: str,
        marker: dict[str, Any],
        *,
        turn_signature: str | None = None,
    ) -> None:
        """Apply one staged `topic_transition` to the graph."""

        raw_summary = marker.get("summary")
        summary = (
            TopicSummary(
                goal=str(raw_summary.get("goal", "")),
                approach=str(raw_summary.get("approach", "")),
                results=str(raw_summary.get("results", "")),
            )
            if isinstance(raw_summary, dict)
            else None
        )
        action = str(marker.get("action", ""))
        if action == "close":
            self._topics.fold_active_and_open(
                session_id,
                summary=summary or TopicSummary(),
                completion=str(marker.get("completion", "done")),
                exclusion_note=marker.get("exclusion_note"),
                candidate_memories=marker.get("candidate_memories") or [],
                turn_signature=turn_signature,
            )
            return
        if action == "return":
            self._topics.apply_return(
                session_id,
                target_topic_id=str(marker.get("topic_id", "")),
                summary=summary,
                turn_signature=turn_signature,
                confidence=1.0,
                source="tool",
            )


def build_topic_tools(
    topic_service: TopicService,
) -> list[
    tuple[ToolDefinition, Callable[[dict[str, Any], ToolExecutionContext], ToolResult]]
]:
    """Return the topic tool definitions paired with their handlers."""

    return _definitions_for(TopicTools(topic_service))


def _definitions_for(
    tools: TopicTools,
) -> list[
    tuple[ToolDefinition, Callable[[dict[str, Any], ToolExecutionContext], ToolResult]]
]:
    """Pair each definition with its bound handler."""

    return [
        (CONTEXT_EXPAND_DEFINITION, tools.expand),
        (TOPIC_CLOSE_DEFINITION, tools.close),
        (TOPIC_RETURN_DEFINITION, tools.resume),
    ]
