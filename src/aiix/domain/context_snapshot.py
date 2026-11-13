"""The frozen, per-inference view of a context graph (`docs/context-graph-design.md` §6).

A `ContextSnapshot` is what an agent knows at one model call: the prompt node's
parts and tool ceiling, the graph text rendered from nodes off the active path, and
the active path itself with each node's exchanges at its fold level. It replaces
the flat canonical inference context. Provider adapters never read a snapshot's
structure; they read its `project()`ion, which is a pure function of it.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from aiix.domain.context_graph import FOLD_LEVELS, PromptPart
from aiix.domain.inference import (
    CanonicalMessage,
    CanonicalToolDefinition,
    InferenceOptions,
    InferenceOrigin,
    InferenceTarget,
)

CONTEXT_SNAPSHOT_VERSION = 1


@dataclass(frozen=True, slots=True)
class SnapshotNode:
    """One node on the active path, with the exchanges it renders."""

    node_id: str
    kind: str
    title: str = ""
    level: str = "expanded"
    messages: tuple[CanonicalMessage, ...] = ()

    def __post_init__(self) -> None:
        if not self.node_id.strip():
            raise ValueError("A snapshot node requires a node_id.")
        if self.kind == "prompt":
            raise ValueError("The prompt root is not a path node; it is the snapshot's prompt.")
        if self.level not in FOLD_LEVELS:
            raise ValueError(f"Unsupported fold level: {self.level}")
        object.__setattr__(self, "messages", tuple(self.messages))

    def to_dict(self) -> dict[str, Any]:
        return {
            "node_id": self.node_id,
            "kind": self.kind,
            "title": self.title,
            "level": self.level,
            "messages": [message.to_dict() for message in self.messages],
        }


@dataclass(frozen=True, slots=True)
class ViewNode:
    """One graph node as this inference saw it, with its fold level."""

    node_id: str
    kind: str
    title: str
    status: str
    container_id: str | None
    level: str
    abstract: str = ""
    details: tuple[tuple[str, str], ...] = ()

    def __post_init__(self) -> None:
        if self.level not in FOLD_LEVELS:
            raise ValueError(f"Unsupported fold level: {self.level}")
        object.__setattr__(self, "details", tuple(self.details))

    def to_dict(self) -> dict[str, Any]:
        return {
            "node_id": self.node_id,
            "kind": self.kind,
            "title": self.title,
            "status": self.status,
            "container_id": self.container_id,
            "level": self.level,
            "abstract": self.abstract,
            "details": {key: value for key, value in self.details},
        }


@dataclass(frozen=True, slots=True)
class ViewEdge:
    """One semantic edge as this inference saw it."""

    source: str
    target: str
    kind: str
    strength: float = 0.0
    structural: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "target": self.target,
            "kind": self.kind,
            "strength": round(self.strength, 4),
            "structural": self.structural,
        }


@dataclass(frozen=True, slots=True)
class GraphView:
    """The lens one inference applied: every node's level and what folded away.

    It is diagnostic: the projection never reads it. Dumps and the live viewer do.
    """

    focus_id: str | None
    nodes: tuple[ViewNode, ...]
    edges: tuple[ViewEdge, ...] = ()
    folded_ids: tuple[str, ...] = ()
    turn_boundary_info_id: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "nodes", tuple(self.nodes))
        object.__setattr__(self, "edges", tuple(self.edges))
        object.__setattr__(self, "folded_ids", tuple(self.folded_ids))

    def to_dict(self) -> dict[str, Any]:
        return {
            "focus_id": self.focus_id,
            "turn_boundary_info_id": self.turn_boundary_info_id,
            "nodes": [node.to_dict() for node in self.nodes],
            "edges": [edge.to_dict() for edge in self.edges],
            "folded_ids": list(self.folded_ids),
        }


@dataclass(frozen=True, slots=True)
class ProjectedRequest:
    """The linear request every provider adapter translates."""

    system_prompt: str
    messages: tuple[CanonicalMessage, ...]
    tools: tuple[CanonicalToolDefinition, ...]


@dataclass(frozen=True, slots=True)
class ContextSnapshot:
    """Complete provider-neutral snapshot for one agent inference."""

    origin: InferenceOrigin
    target: InferenceTarget
    prompt: tuple[PromptPart, ...]
    tools: tuple[CanonicalToolDefinition, ...]
    path: tuple[SnapshotNode, ...]
    graph: tuple[PromptPart, ...] = ()
    options: InferenceOptions = InferenceOptions()
    # The lens this inference applied to the agent's context graph, when it has
    # one; the projection never reads it.
    view: GraphView | None = None
    snapshot_version: int = CONTEXT_SNAPSHOT_VERSION

    def __post_init__(self) -> None:
        if self.snapshot_version != CONTEXT_SNAPSHOT_VERSION:
            raise ValueError(f"Unsupported context snapshot version: {self.snapshot_version}")
        if not self.origin.session_id or not self.origin.runtime_id:
            raise ValueError("Context snapshot session_id and runtime_id are required.")
        if not self.target.model or not self.target.adapter_type:
            raise ValueError("Context snapshot model and adapter_type are required.")
        object.__setattr__(self, "prompt", tuple(self.prompt))
        object.__setattr__(self, "graph", tuple(self.graph))
        object.__setattr__(self, "tools", tuple(self.tools))
        object.__setattr__(self, "path", tuple(self.path))
        if not self.path:
            raise ValueError("A context snapshot requires at least one path node.")
        if any(part.section == "graph" for part in self.prompt):
            raise ValueError("Graph-rendered parts belong in the snapshot's graph section.")
        if any(part.section != "graph" for part in self.graph):
            raise ValueError("The snapshot's graph section holds only graph parts.")
        node_ids = [node.node_id for node in self.path]
        if len(node_ids) != len(set(node_ids)):
            raise ValueError("Context snapshot path node IDs must be unique.")
        info_ids = [message.sys.info_id for message in self.messages]
        info_ids.extend(
            tool_call.sys.info_id
            for message in self.messages
            for tool_call in message.tool_calls
        )
        if len(info_ids) != len(set(info_ids)):
            raise ValueError("Context snapshot information IDs must be unique.")
        tool_names = [tool.name for tool in self.tools]
        if len(tool_names) != len(set(tool_names)):
            raise ValueError("Context snapshot tool names must be unique.")

    @property
    def focus(self) -> SnapshotNode:
        """Return the innermost path node: the one the conversation is in."""

        return self.path[-1]

    @property
    def messages(self) -> tuple[CanonicalMessage, ...]:
        """Return the active path's exchanges in projection order.

        Each path node contributes its own exchanges, outermost first. Interleaving
        a container's exchanges with a descendant's by transcript position arrives
        with nested topics and claimed exchanges (design phases 3–5).
        """

        return tuple(message for node in self.path for message in node.messages)

    def system_parts(self) -> tuple[PromptPart, ...]:
        """Return system-text parts in projection order: stable prompt first.

        Graph parts change whenever the graph does, so they come after every prompt
        part rather than between them, which keeps the prompt prefix byte-stable for
        provider prompt caching (D7).
        """

        return self.prompt + self.graph

    def project(self) -> ProjectedRequest:
        """Lower the snapshot into the linear request adapters translate."""

        return ProjectedRequest(
            system_prompt="\n\n".join(
                part.content.strip() for part in self.system_parts() if part.content.strip()
            ),
            messages=self.messages,
            tools=self.tools,
        )

    def to_dict(self) -> dict[str, Any]:
        """Return the stable JSON representation used by dumps and the viewer."""

        return {
            "snapshot_version": self.snapshot_version,
            "origin": {
                "session_id": self.origin.session_id,
                "runtime_id": self.origin.runtime_id,
                "agent_area": self.origin.agent_area,
                "workspace": self.origin.workspace,
                "parent_runtime_id": self.origin.parent_runtime_id,
            },
            "target": {
                "model": self.target.model,
                "adapter_type": self.target.adapter_type,
                "credential_name": self.target.credential_name,
            },
            "prompt": [part.to_dict() for part in self.prompt],
            "graph": [part.to_dict() for part in self.graph],
            "tools": [tool.to_dict() for tool in self.tools],
            "path": [node.to_dict() for node in self.path],
            "view": None if self.view is None else self.view.to_dict(),
            "options": {
                "max_output_tokens": self.options.max_output_tokens,
                "temperature": self.options.temperature,
                "stop_sequences": list(self.options.stop_sequences),
            },
        }
