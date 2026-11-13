"""Apply the context graph's lens to one inference's messages (design §7).

The lens decides, per inference, how much of each job and subagent node the
model sees. A node renders at its *anchor* — the tool call that started it, in its
container's thread. Folded (`summary`), every exchange the node claimed (status
polls, the start notice, the completion) disappears from the message list and the
anchor's tool result is rewritten into one compact line block carrying the
outcome. `expanded`, the claimed exchanges stay where they are.

Two rules keep this safe for providers:

- **Pairing (D5, G4).** A claim is either a whole message or one tool call; a
  claimed call is removed together with its result, and an assistant message left
  with neither text nor calls is dropped. A call/result pair is never split.
- **Fold horizon (D7).** Only exchanges before the current turn's first message
  fold, and the anchor shows only what was known before that boundary. Inside a
  turn, everything earlier is therefore byte-stable — which is what provider
  prompt caching and Anthropic thinking continuation need — and the turn's own
  exchanges, including a completion that started a drain-only turn, are always
  shown in full.

A claim whose owner's anchor is not in this message list (a job started in
another topic, a job handed over by a subagent) is never folded: the agent would
otherwise lose the exchange without seeing where it went (G5).
"""

from __future__ import annotations

from dataclasses import dataclass, replace

from aiix.domain.context_graph import (
    ContextGraph,
    ContextNode,
    JobNode,
    PromptNode,
    SubagentNode,
    TopicNode,
)
from aiix.domain.context_snapshot import GraphView, ViewEdge, ViewNode
from aiix.domain.inference import CanonicalMessage
from aiix.domain.context_indexer import (
    JOB_COMPLETION_PREFIX,
    SUBAGENT_COMPLETION_PREFIX,
    SUBAGENT_LOST_PREFIX,
)

_STDOUT_TAIL = 600
_STDERR_TAIL = 300
_RESULT_LIMIT = 2000


@dataclass(frozen=True, slots=True)
class LensResult:
    """The folded message list and the view that describes it."""

    messages: tuple[CanonicalMessage, ...]
    view: GraphView | None


def apply_lens(
    graph: ContextGraph | None,
    messages: list[CanonicalMessage] | tuple[CanonicalMessage, ...],
    *,
    turn_boundary_info_id: str | None = None,
) -> LensResult:
    """Fold claimed exchanges into their anchors and describe every node's level."""

    messages = tuple(messages)
    if graph is None:
        return LensResult(messages=messages, view=None)

    index_of = {message.sys.info_id: index for index, message in enumerate(messages)}
    boundary = index_of.get(turn_boundary_info_id or "", len(messages))
    call_index: dict[str, int] = {}
    for index, message in enumerate(messages):
        for call in message.tool_calls:
            call_index[call.sys.info_id] = index
    result_index: dict[str, int] = {
        str(message.sys.parent_id): index
        for index, message in enumerate(messages)
        if message.kind == "tool_result" and message.sys.parent_id
    }

    def before_boundary(item_id: str) -> bool:
        """Return whether a message or tool call (with its result) is foldable."""

        if item_id in call_index:
            return call_index[item_id] < boundary and result_index.get(item_id, boundary) < boundary
        return index_of.get(item_id, boundary) < boundary

    anchored: dict[str, ContextNode] = {}
    foldable_anchor: set[str] = set()
    for node in graph.nodes.values():
        anchor = node.anchor
        if anchor is None or anchor not in call_index or anchor not in result_index:
            continue
        anchored[node.node_id] = node
        if before_boundary(anchor):
            foldable_anchor.add(node.node_id)

    folded: set[str] = set()
    for item_id, owner_id in graph.claims.items():
        if owner_id in foldable_anchor and before_boundary(item_id):
            if item_id in call_index or item_id in index_of:
                folded.add(item_id)

    rewrites: dict[int, str] = {}
    for node_id in foldable_anchor:
        node = anchored[node_id]
        rewrites[result_index[str(node.anchor)]] = _render_anchor(
            node,
            completed=_completion_seen(graph, node_id, messages, index_of, boundary),
            folded=sum(1 for item, owner in graph.claims.items() if owner == node_id and item in folded),
        )

    folded_calls = {item for item in folded if item in call_index}
    projected: list[CanonicalMessage] = []
    for index, message in enumerate(messages):
        if message.sys.info_id in folded:
            continue
        if message.kind == "tool_result" and str(message.sys.parent_id) in folded_calls:
            continue
        if message.tool_calls and any(call.sys.info_id in folded_calls for call in message.tool_calls):
            remaining = tuple(
                call for call in message.tool_calls if call.sys.info_id not in folded_calls
            )
            if not remaining and not message.content.strip():
                continue
            message = replace(message, tool_calls=remaining)
        if index in rewrites:
            message = replace(message, content=rewrites[index])
        projected.append(message)

    return LensResult(
        messages=tuple(projected),
        view=_view(graph, anchored, foldable_anchor, folded, turn_boundary_info_id),
    )


def _completion_seen(
    graph: ContextGraph,
    node_id: str,
    messages: tuple[CanonicalMessage, ...],
    index_of: dict[str, int],
    boundary: int,
) -> bool:
    """Return whether the node's completion arrived before the turn boundary."""

    for item_id, owner_id in graph.claims.items():
        if owner_id != node_id or item_id not in index_of:
            continue
        if index_of[item_id] >= boundary:
            continue
        content = messages[index_of[item_id]].content
        if content.startswith(
            (JOB_COMPLETION_PREFIX, SUBAGENT_COMPLETION_PREFIX, SUBAGENT_LOST_PREFIX)
        ):
            return True
    return False


def _render_anchor(node: ContextNode, *, completed: bool, folded: int) -> str:
    """Render a folded node in place of its anchor's tool result."""

    hint = f'context_expand("{node.node_id}")'
    if isinstance(node, JobNode):
        status = node.status if completed else "running"
        lines = [
            f"[context node {node.node_id} - detached job via shell_command] {node.title}",
            f"command: {node.command}",
            f"status: {status}",
        ]
        if completed and node.outcome is not None:
            if node.outcome.error:
                lines.append(f"error: {node.outcome.error}")
            if node.outcome.stdout_tail.strip():
                lines.append("stdout tail:\n" + node.outcome.stdout_tail[-_STDOUT_TAIL:])
            if node.outcome.stderr_tail.strip():
                lines.append("stderr tail:\n" + node.outcome.stderr_tail[-_STDERR_TAIL:])
        lines.append(
            f"(folded {folded} job exchange{'s' if folded != 1 else ''}; {hint} for detail)"
        )
        return "\n".join(lines)
    if isinstance(node, SubagentNode):
        status = node.status if completed else "running"
        lines = [
            f"[context node {node.node_id} - subagent via start_subagent] {node.title}",
            f"area: {node.agent_area or 'default'}",
            f"task: {node.abstract}",
            f"status: {status}",
        ]
        if completed and node.outcome is not None:
            if node.outcome.result.strip():
                lines.append("result:\n" + node.outcome.result.strip()[:_RESULT_LIMIT])
            if node.outcome.critical_steps:
                lines.append(
                    "critical steps:\n"
                    + "\n".join(f"- {step}" for step in node.outcome.critical_steps)
                )
            if node.outcome.references:
                lines.append("references: " + ", ".join(node.outcome.references))
        lines.append(f"({hint} for detail)")
        return "\n".join(lines)
    return node.title


def _view(
    graph: ContextGraph,
    anchored: dict[str, ContextNode],
    foldable_anchor: set[str],
    folded: set[str],
    boundary: str | None,
) -> GraphView:
    """Describe the level every node rendered at for this inference."""

    path = set(graph.active_path())
    nodes: list[ViewNode] = []
    for node in graph.nodes.values():
        if isinstance(node, PromptNode) or node.node_id in path:
            level = "expanded"
        elif isinstance(node, TopicNode):
            level = "hidden" if node.status == "archived" else "headline"
        elif node.node_id in anchored:
            level = "summary" if node.node_id in foldable_anchor else "expanded"
        else:
            level = "hidden"
        nodes.append(
            ViewNode(
                node_id=node.node_id,
                kind=node.kind,
                title=node.title,
                status=node.status,
                container_id=node.container_id,
                level=level,
                abstract=node.abstract,
                details=_details(graph, node),
            )
        )
    return GraphView(
        focus_id=graph.focus_id,
        nodes=tuple(nodes),
        edges=tuple(
            ViewEdge(edge.source, edge.target, edge.kind, edge.strength, edge.structural)
            for edge in graph.edges
        ),
        folded_ids=tuple(sorted(folded)),
        turn_boundary_info_id=boundary,
    )


def _details(graph: ContextGraph, node: ContextNode) -> tuple[tuple[str, str], ...]:
    """Return a node's kind-specific facts as display strings."""

    claims = len(graph.claimed_by(node.node_id))
    if isinstance(node, TopicNode):
        items = [
            ("origin", node.origin),
            ("completion", node.completion),
            ("segments", str(len(node.segments))),
        ]
        if node.summary.goal:
            items.append(("goal", node.summary.goal))
        if node.attachments.memory_refs:
            items.append(
                ("memory", ", ".join(f"{ref.memory_class}:{ref.key}" for ref in node.attachments.memory_refs))
            )
        if node.attachments.tool_overlay is not None:
            items.append(("tool overlay", ", ".join(node.attachments.tool_overlay)))
        return tuple(items)
    if isinstance(node, JobNode):
        items = [("command", node.command), ("anchor", str(node.anchor_info_id)), ("claims", str(claims))]
        if node.outcome is not None:
            if node.outcome.error:
                items.append(("error", node.outcome.error))
            if node.outcome.stdout_tail:
                items.append(("stdout tail", node.outcome.stdout_tail[-400:]))
        return tuple(items)
    if isinstance(node, SubagentNode):
        items = [("area", node.agent_area), ("anchor", str(node.anchor_info_id)), ("claims", str(claims))]
        if node.outcome is not None and node.outcome.result:
            items.append(("result", node.outcome.result[:400]))
        return tuple(items)
    if isinstance(node, PromptNode):
        return (("fixed parts", str(len(node.fixed_parts))),)
    return ()
