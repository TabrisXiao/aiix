"""Durable context-graph records (`docs/context-graph-design.md`).

A context graph indexes what one agent knows. It never owns content it can
reference: the append-only transcript keeps every message, the child `AgentRecord`
keeps a subagent's own graph, and the job spool keeps a job's logs. Nodes hold
identity, attributes, summaries, and references (D2).

Two structures overlay the nodes (D4):

- **containment** is a tree. Every node but the root names exactly one
  `container_id`; containment alone decides nesting, render order, and fold scope;
- **semantic edges** may form any shape and never affect order.

Node identities are reused rather than minted (D3): the prompt root is `prompt`, a
topic keeps its `top_N` id, a subagent node is the child's `runtime_id`, and a job
node is the job's originating `signature`.

The records here are pure data plus their JSON projection. Only *structural* rules
that need no transcript are enforced on load, so a corrupt record cannot enter
memory; anything repair can reconcile idempotently (a missing active topic) is left
loadable.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any, ClassVar

from aiix.domain.topics import (
    TOPIC_COMPLETIONS,
    TOPIC_ORIGINS,
    TOPIC_STATUSES,
    TopicCandidateMemory,
    TopicDecision,
    TopicSegment,
    TopicStats,
    TopicSummary,
    TopicUsageEntry,
)

CONTEXT_GRAPH_VERSION = 1
PROMPT_NODE_ID = "prompt"

FOLD_LEVELS = ("hidden", "headline", "summary", "expanded")
# `contains` is not stored as an edge: it is each node's `container_id` (D4).
CONTEXT_EDGE_KINDS = frozenset(
    {
        "subtask_of",
        "relates_to",
        "blocked_by",
        "depends_on",
        "references",
        "handed_off_to",
    }
)
MEMORY_REF_CLASSES = frozenset({"experience", "key_info", "terms"})
PROMPT_PART_SECTIONS = frozenset({"instructions", "custom", "graph"})
# The single topic a `normal_engine` agent (and every subagent) runs in: the
# degenerate graph policy of D6, which never folds.
ROOT_TOPIC_ID = "top_root"
MODULE_KIND_PREFIX = "module."


def _clean(value: Any) -> str:
    """Coerce one stored scalar into a stripped string."""

    return "" if value is None else str(value).strip()


def _optional(value: Any) -> str | None:
    """Coerce one optional stored scalar into a stripped string or None."""

    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _string_list(value: Any, *, field_name: str) -> list[str]:
    """Read a stored list of non-empty strings."""

    if value is None:
        return []
    if not isinstance(value, list):
        raise ValueError(f"Context graph field '{field_name}' must be an array.")
    return [text for text in (_clean(item) for item in value) if text]


def _dict_list(value: Any, *, field_name: str) -> list[dict[str, Any]]:
    """Read a stored list of objects, rejecting a non-array."""

    if value is None:
        return []
    if not isinstance(value, list):
        raise ValueError(f"Context graph field '{field_name}' must be an array.")
    return [item for item in value if isinstance(item, dict)]


def is_module_node_kind(kind: str) -> bool:
    """Return whether `kind` names a module kind `module.<module_id>.<kind>`."""

    if not kind.startswith(MODULE_KIND_PREFIX):
        return False
    parts = kind[len(MODULE_KIND_PREFIX) :].split(".")
    return len(parts) == 2 and all(part.strip() for part in parts)


# -- Leaf records ----------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class PromptPart:
    """One ordered piece of system text, with provenance.

    `section` says which part of the context it belongs to: the prompt node's
    `instructions` or `custom` content (global memory, module context), or `graph`
    text rendered from non-path nodes (index, recent results, guidance). Modules
    build parts without choosing a section; the context engineer files them.
    """

    kind: str
    source: str
    content: str
    section: str = "instructions"

    def __post_init__(self) -> None:
        if not self.kind.strip() or not self.source.strip():
            raise ValueError("A prompt part requires a kind and a source.")
        if self.section not in PROMPT_PART_SECTIONS:
            raise ValueError(f"Unsupported prompt part section: {self.section}")

    def in_section(self, section: str) -> "PromptPart":
        """Return this part filed under `section`."""

        return PromptPart(
            kind=self.kind, source=self.source, content=self.content, section=section
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "source": self.source,
            "section": self.section,
            "content": self.content,
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "PromptPart":
        return cls(
            kind=_clean(payload.get("kind")),
            source=_clean(payload.get("source")),
            content=str(payload.get("content", "")),
            section=_clean(payload.get("section")) or "instructions",
        )


@dataclass(slots=True)
class MemoryRef:
    """Reference one memory item attached to a node, by class and key."""

    memory_class: str
    key: str
    revision: int = 0

    def __post_init__(self) -> None:
        # Behavior and conversation memory are global: they belong on the prompt
        # node's fixed parts, never on a topic (§4.1).
        if self.memory_class not in MEMORY_REF_CLASSES:
            raise ValueError(f"Unsupported node memory class: {self.memory_class}")
        if not self.key.strip():
            raise ValueError("A memory reference requires a key.")

    def to_dict(self) -> dict[str, Any]:
        return {"memory_class": self.memory_class, "key": self.key, "revision": self.revision}

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "MemoryRef":
        return cls(
            memory_class=_clean(payload.get("memory_class")),
            key=_clean(payload.get("key")),
            revision=int(payload.get("revision", 0) or 0),
        )


@dataclass(slots=True)
class NodeAttachments:
    """Hold what a node carries besides its own content."""

    memory_refs: list[MemoryRef] = field(default_factory=list)

    @property
    def is_empty(self) -> bool:
        return not self.memory_refs

    def to_dict(self) -> dict[str, Any]:
        return {"memory_refs": [ref.to_dict() for ref in self.memory_refs]}

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "NodeAttachments":
        return cls(
            memory_refs=[
                MemoryRef.from_dict(item)
                for item in _dict_list(payload.get("memory_refs"), field_name="memory_refs")
            ],
        )


# -- Nodes ----------------------------------------------------------------------


@dataclass(slots=True)
class ContextNode:
    """Represent one context node: a typed, titled index entry.

    Each kind is a subclass naming its `KIND` and status vocabulary; kind-specific
    fields serialize under `payload`. The node id is the graph's map key.
    """

    KIND: ClassVar[str] = ""
    STATUSES: ClassVar[frozenset[str]] = frozenset()

    node_id: str
    title: str
    abstract: str
    status: str
    created_at: str
    updated_at: str
    container_id: str | None = None
    attachments: NodeAttachments = field(default_factory=NodeAttachments)

    def __post_init__(self) -> None:
        if not self.node_id.strip():
            raise ValueError("Context node node_id must not be empty.")
        if self.container_id == self.node_id:
            raise ValueError(f"Context node '{self.node_id}' contains itself.")
        if self.STATUSES and self.status not in self.STATUSES:
            raise ValueError(
                f"Context node '{self.node_id}' has unsupported {self.kind} status: "
                f"{self.status!r}"
            )

    @property
    def kind(self) -> str:
        """Return this node's kind name."""

        return self.KIND

    @property
    def anchor(self) -> str | None:
        """Return the exchange this node renders at, for kinds that have one."""

        return None

    def payload_dict(self) -> dict[str, Any]:
        """Return this kind's own fields as JSON."""

        return {}

    @classmethod
    def payload_fields(cls, payload: dict[str, Any]) -> dict[str, Any]:
        """Return constructor arguments for this kind's own fields."""

        _ = payload
        return {}

    def to_dict(self) -> dict[str, Any]:
        """Convert the node into a sparse serializable dictionary.

        The node id is the map key and is not repeated; empty attachments are
        omitted, matching the session file's sparse nesting rule.
        """

        payload: dict[str, Any] = {
            "kind": self.kind,
            "title": self.title,
            "abstract": self.abstract,
            "status": self.status,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "container_id": self.container_id,
            "payload": self.payload_dict(),
        }
        if not self.attachments.is_empty:
            payload["attachments"] = self.attachments.to_dict()
        return payload


@dataclass(slots=True)
class PromptNode(ContextNode):
    """The graph root: global, topic-independent context (§4.1).

    Instructions and the tool ceiling are re-derived at every inference. Only parts
    fixed at the session's first inference (behavior and conversation memory) are
    snapshotted here, so they stay byte-stable across turns (D7).
    """

    KIND: ClassVar[str] = "prompt"
    STATUSES: ClassVar[frozenset[str]] = frozenset({"active"})

    fixed_parts: list[PromptPart] = field(default_factory=list)

    def payload_dict(self) -> dict[str, Any]:
        return {"fixed_parts": [part.to_dict() for part in self.fixed_parts]}

    @classmethod
    def payload_fields(cls, payload: dict[str, Any]) -> dict[str, Any]:
        return {
            "fixed_parts": [
                PromptPart.from_dict(item)
                for item in _dict_list(payload.get("fixed_parts"), field_name="fixed_parts")
            ]
        }


@dataclass(slots=True)
class TopicNode(ContextNode):
    """One topic: a titled, summarizable view over the transcript (§4.2).

    A topic owns no messages, only ordered segments over the append-only
    transcript, so folding, rollback, and subdivision are metadata operations.
    `last_info_id is None` on its final segment means "open through the current
    end of the transcript", legal only on the ACTIVE topic.
    """

    KIND: ClassVar[str] = "topic"
    STATUSES: ClassVar[frozenset[str]] = TOPIC_STATUSES

    container_id: str | None = PROMPT_NODE_ID
    attachments: NodeAttachments = field(default_factory=NodeAttachments)
    completion: str = "in_progress"
    # Why the node exists: `triage` seeds a session's first topic, `subdivide`
    # creates the children of an oversized one, and `recovery` marks a node
    # reactivated by hydrate-repair rather than by a classifier decision.
    origin: str = "pivot"
    segments: list[TopicSegment] = field(default_factory=list)
    summary: TopicSummary = field(default_factory=TopicSummary)
    stats: TopicStats = field(default_factory=TopicStats)
    usage_log: list[TopicUsageEntry] = field(default_factory=list)
    # Set when a direction was rejected; the one-liner that survives pruning.
    exclusion_note: str | None = None
    candidate_memories: list[TopicCandidateMemory] = field(default_factory=list)

    def __post_init__(self) -> None:
        # Explicit base call: zero-argument `super()` breaks on slotted dataclasses
        # before Python 3.14.
        ContextNode.__post_init__(self)
        if self.completion not in TOPIC_COMPLETIONS:
            raise ValueError(f"Unsupported topic completion: {self.completion}")
        if self.origin not in TOPIC_ORIGINS:
            raise ValueError(f"Unsupported topic origin: {self.origin}")
        for index, segment in enumerate(self.segments):
            if segment.is_open and index != len(self.segments) - 1:
                raise ValueError(
                    f"Topic '{self.node_id}' holds an open segment before its last."
                )

    @property
    def open_segment(self) -> TopicSegment | None:
        """Return this node's trailing open segment when it has one."""

        if self.segments and self.segments[-1].is_open:
            return self.segments[-1]
        return None

    def payload_dict(self) -> dict[str, Any]:
        return {
            "completion": self.completion,
            "origin": self.origin,
            "segments": [segment.to_dict() for segment in self.segments],
            "summary": self.summary.to_dict(),
            "stats": self.stats.to_dict(),
            "usage_log": [entry.to_dict() for entry in self.usage_log],
            "exclusion_note": self.exclusion_note,
            "candidate_memories": [item.to_dict() for item in self.candidate_memories],
        }

    @classmethod
    def payload_fields(cls, payload: dict[str, Any]) -> dict[str, Any]:
        raw_summary = payload.get("summary") or {}
        raw_stats = payload.get("stats") or {}
        return {
            "completion": _clean(payload.get("completion")) or "in_progress",
            "origin": _clean(payload.get("origin")) or "pivot",
            "segments": [
                TopicSegment.from_dict(item)
                for item in _dict_list(payload.get("segments"), field_name="segments")
            ],
            "summary": TopicSummary.from_dict(
                raw_summary if isinstance(raw_summary, dict) else {}
            ),
            "stats": TopicStats.from_dict(raw_stats if isinstance(raw_stats, dict) else {}),
            "usage_log": [
                TopicUsageEntry.from_dict(item)
                for item in _dict_list(payload.get("usage_log"), field_name="usage_log")
            ],
            "exclusion_note": _optional(payload.get("exclusion_note")),
            "candidate_memories": [
                TopicCandidateMemory.from_dict(item)
                for item in _dict_list(
                    payload.get("candidate_memories"), field_name="candidate_memories"
                )
            ],
        }


@dataclass(slots=True)
class SubagentOutcome:
    """Hold a delegation's parsed completion, once it has one."""

    result: str = ""
    critical_steps: list[str] = field(default_factory=list)
    references: list[str] = field(default_factory=list)
    confidence: float = 0.0
    yield_summary: str | None = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "result": self.result,
            "critical_steps": list(self.critical_steps),
            "references": list(self.references),
            "confidence": round(self.confidence, 4),
        }
        if self.yield_summary is not None:
            payload["yield_summary"] = self.yield_summary
        return payload

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "SubagentOutcome":
        return cls(
            result=str(payload.get("result", "")),
            critical_steps=_string_list(
                payload.get("critical_steps"), field_name="critical_steps"
            ),
            references=_string_list(payload.get("references"), field_name="references"),
            confidence=float(payload.get("confidence", 0.0) or 0.0),
            yield_summary=_optional(payload.get("yield_summary")),
        )


@dataclass(slots=True)
class SubagentNode(ContextNode):
    """One delegation (§4.3); the node id is the child's `runtime_id`.

    The child's own graph is its inner subgraph, stored on the child `AgentRecord`
    and reached through the node id (G3); it is never copied here.
    """

    KIND: ClassVar[str] = "subagent"
    STATUSES: ClassVar[frozenset[str]] = frozenset(
        {"running", "completed", "yielded", "iteration_limit", "failed", "interrupted", "lost"}
    )

    anchor_info_id: str | None = None
    agent_area: str = ""
    outcome: SubagentOutcome | None = None

    @property
    def anchor(self) -> str | None:
        return self.anchor_info_id

    def payload_dict(self) -> dict[str, Any]:
        return {
            "anchor_info_id": self.anchor_info_id,
            "agent_area": self.agent_area,
            "outcome": None if self.outcome is None else self.outcome.to_dict(),
        }

    @classmethod
    def payload_fields(cls, payload: dict[str, Any]) -> dict[str, Any]:
        raw_outcome = payload.get("outcome")
        return {
            "anchor_info_id": _optional(payload.get("anchor_info_id")),
            "agent_area": _clean(payload.get("agent_area")),
            "outcome": (
                SubagentOutcome.from_dict(raw_outcome)
                if isinstance(raw_outcome, dict)
                else None
            ),
        }


@dataclass(slots=True)
class JobOutcome:
    """Hold a finished job's result, copied at completion.

    Retention may delete the spool, so the node must render its outcome without it
    (G8). The tails are bounded by the writer, not here.
    """

    exit_code: int | None = None
    error: str | None = None
    stdout_tail: str = ""
    stderr_tail: str = ""
    finished_at: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "exit_code": self.exit_code,
            "error": self.error,
            "stdout_tail": self.stdout_tail,
            "stderr_tail": self.stderr_tail,
            "finished_at": self.finished_at,
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "JobOutcome":
        raw_exit = payload.get("exit_code")
        return cls(
            exit_code=None if raw_exit is None else int(raw_exit),
            error=_optional(payload.get("error")),
            stdout_tail=str(payload.get("stdout_tail", "")),
            stderr_tail=str(payload.get("stderr_tail", "")),
            finished_at=_optional(payload.get("finished_at")),
        )


@dataclass(slots=True)
class JobNode(ContextNode):
    """One detached shell job (§4.4); the node id is the job signature.

    The signature also names the spool; spool internals (manifest, heartbeat,
    supervisor) stay in the spool and are reached on demand.
    """

    KIND: ClassVar[str] = "job"
    STATUSES: ClassVar[frozenset[str]] = frozenset(
        {"running", "completed", "failed", "cancelled", "lost"}
    )

    command: str = ""
    anchor_info_id: str | None = None
    outcome: JobOutcome | None = None

    @property
    def anchor(self) -> str | None:
        return self.anchor_info_id

    def payload_dict(self) -> dict[str, Any]:
        return {
            "command": self.command,
            "anchor_info_id": self.anchor_info_id,
            "outcome": None if self.outcome is None else self.outcome.to_dict(),
        }

    @classmethod
    def payload_fields(cls, payload: dict[str, Any]) -> dict[str, Any]:
        raw_outcome = payload.get("outcome")
        return {
            "command": str(payload.get("command", "")),
            "anchor_info_id": _optional(payload.get("anchor_info_id")),
            "outcome": (
                JobOutcome.from_dict(raw_outcome) if isinstance(raw_outcome, dict) else None
            ),
        }


COMPACTION_NODE_ID = "compaction"


def compaction_node_id(scope_id: str | None = None) -> str:
    """Return the compaction node id for one scope.

    A linear conversation has one scope, the whole transcript (`compaction`, in the
    prompt root). Under the topic engine each topic's thread is its own scope
    (`compaction.<topic_id>`, inside that topic).
    """

    return COMPACTION_NODE_ID if scope_id is None else f"{COMPACTION_NODE_ID}.{scope_id}"


@dataclass(slots=True)
class CompactionNode(ContextNode):
    """One scope's durable context compaction (G11); at most one per scope.

    Messages up to and including `through_info_id` are replaced by `summary`, and
    each tool-result message named in `tool_summaries` renders as that short text
    instead of its stored content. The transcript itself is never changed, and
    the node only changes when a compaction runs, so the compacted context stays
    byte-stable between compactions (D7).
    """

    KIND: ClassVar[str] = "compaction"
    STATUSES: ClassVar[frozenset[str]] = frozenset({"active"})

    through_info_id: str | None = None
    summary: str = ""
    tool_summaries: dict[str, str] = field(default_factory=dict)
    compactions: int = 0
    # Original graph block digest -> retained characters. A changed block is
    # rendered in full until it needs compaction in its own right.
    graph_part_limits: dict[str, int] = field(default_factory=dict)

    def payload_dict(self) -> dict[str, Any]:
        return {
            "through_info_id": self.through_info_id,
            "summary": self.summary,
            "tool_summaries": dict(self.tool_summaries),
            **({"graph_part_limits": dict(self.graph_part_limits)} if self.graph_part_limits else {}),
            "compactions": self.compactions,
        }

    @classmethod
    def payload_fields(cls, payload: dict[str, Any]) -> dict[str, Any]:
        raw_summaries = payload.get("tool_summaries") or {}
        if not isinstance(raw_summaries, dict):
            raise ValueError("Compaction tool_summaries must be an object.")
        raw_count = payload.get("compactions", 0)
        limits = payload.get("graph_part_limits", {})
        if not isinstance(limits, dict) or any(type(v) is not int or v < 0 for v in limits.values()):
            raise ValueError("Compaction graph_part_limits must contain nonnegative integers.")
        return {
            "through_info_id": _optional(payload.get("through_info_id")),
            "summary": str(payload.get("summary", "")),
            "tool_summaries": {str(key): str(value) for key, value in raw_summaries.items()},
            "graph_part_limits": dict(limits),
            "compactions": int(raw_count) if isinstance(raw_count, int) else 0,
        }


@dataclass(slots=True)
class ModuleNode(ContextNode):
    """Preserve a node of an unregistered module kind verbatim.

    A disabled module's nodes must survive untouched so re-enabling restores them,
    so its kind and payload are carried, never interpreted.
    """

    module_kind: str = ""
    data: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        ContextNode.__post_init__(self)
        if not is_module_node_kind(self.module_kind):
            raise ValueError(f"Not a module node kind: {self.module_kind!r}")

    @property
    def kind(self) -> str:
        return self.module_kind

    def payload_dict(self) -> dict[str, Any]:
        return dict(self.data)


# -- Kind registry --------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ContextNodeKind:
    """Describe where one node class may sit and what it may claim."""

    node_type: type[ContextNode]
    # Kinds this kind may be contained by. The root (`prompt`) has none.
    allowed_containers: frozenset[str]
    # Whether nodes of this kind may claim transcript exchanges (§3.2).
    claims_exchanges: bool = False

    @property
    def name(self) -> str:
        return self.node_type.KIND


CORE_NODE_KINDS = (
    ContextNodeKind(PromptNode, frozenset()),
    ContextNodeKind(TopicNode, frozenset({"prompt", "topic"})),
    ContextNodeKind(SubagentNode, frozenset({"topic"}), claims_exchanges=True),
    ContextNodeKind(JobNode, frozenset({"topic"}), claims_exchanges=True),
    ContextNodeKind(CompactionNode, frozenset({"prompt", "topic"})),
)

# An unregistered module kind may sit where a module kind may sit, and nothing
# can be placed inside it, because its payload is opaque.
_UNREGISTERED_MODULE_KIND_CONTAINERS = frozenset({"prompt", "topic"})


class ContextNodeKindRegistry:
    """Hold the node kinds a graph may contain.

    Core kinds are always present. Modules register `module.<module_id>.<kind>`
    node classes; a module kind that is not registered (its module is disabled)
    still loads, preserved as a `ModuleNode`.
    """

    def __init__(self, kinds: Iterable[ContextNodeKind] = ()) -> None:
        self._kinds: dict[str, ContextNodeKind] = {kind.name: kind for kind in CORE_NODE_KINDS}
        for kind in kinds:
            self.register(kind)

    def register(self, kind: ContextNodeKind) -> None:
        """Register one module kind, rejecting core names and duplicates."""

        if not is_module_node_kind(kind.name):
            raise ValueError(
                f"Module node kinds must be named module.<module_id>.<kind>: {kind.name}"
            )
        if kind.name in self._kinds:
            raise ValueError(f"Context node kind already registered: {kind.name}")
        if not kind.allowed_containers:
            raise ValueError(f"Module kind '{kind.name}' must name its containers.")
        unknown = kind.allowed_containers - set(self._kinds)
        if unknown:
            raise ValueError(
                f"Module kind '{kind.name}' names unknown containers: "
                + ", ".join(sorted(unknown))
            )
        self._kinds[kind.name] = kind

    def get(self, name: str) -> ContextNodeKind | None:
        """Return the registered kind, or None."""

        return self._kinds.get(name)

    def allowed_containers(self, name: str) -> frozenset[str]:
        """Return the container kinds allowed for `name`."""

        kind = self._kinds.get(name)
        if kind is not None:
            return kind.allowed_containers
        return _UNREGISTERED_MODULE_KIND_CONTAINERS

    def claims_exchanges(self, name: str) -> bool:
        """Return whether nodes of `name` may claim exchanges."""

        kind = self._kinds.get(name)
        return kind is not None and kind.claims_exchanges

    def load_node(self, payload: dict[str, Any], *, node_id: str) -> ContextNode:
        """Build one node from stored JSON data, validating its kind and status."""

        kind_name = _clean(payload.get("kind"))
        raw_payload = payload.get("payload") or {}
        if not isinstance(raw_payload, dict):
            raise ValueError(f"Context node '{node_id}' payload must be an object.")
        raw_attachments = payload.get("attachments") or {}
        header: dict[str, Any] = {
            "node_id": node_id,
            "title": str(payload.get("title", "")),
            "abstract": str(payload.get("abstract", "")),
            "status": _clean(payload.get("status")),
            "created_at": _clean(payload.get("created_at")),
            "updated_at": _clean(payload.get("updated_at")),
            "container_id": _optional(payload.get("container_id")),
            "attachments": NodeAttachments.from_dict(
                raw_attachments if isinstance(raw_attachments, dict) else {}
            ),
        }
        kind = self._kinds.get(kind_name)
        if kind is None:
            if not is_module_node_kind(kind_name):
                raise ValueError(
                    f"Context node '{node_id}' has unsupported kind: {kind_name!r}"
                )
            return ModuleNode(**header, module_kind=kind_name, data=dict(raw_payload))
        node_type = kind.node_type
        return node_type(**header, **node_type.payload_fields(raw_payload))


CORE_KIND_REGISTRY = ContextNodeKindRegistry()


# -- Edges ------------------------------------------------------------------------


@dataclass(slots=True)
class ContextEdge:
    """Relate two nodes semantically: source --kind--> target.

    Semantic edges never affect order or nesting (D4). Containment is not an edge.
    """

    source: str
    target: str
    kind: str = "relates_to"
    strength: float = 0.0
    signals: dict[str, float] = field(default_factory=dict)
    updated_at: str = ""
    # Created by the graph's own shape (e.g. subdivision) rather than observed, so
    # decay must not erode it.
    structural: bool = False

    def __post_init__(self) -> None:
        if self.kind == "contains":
            raise ValueError("Containment is a node's container_id, not an edge.")
        if self.kind not in CONTEXT_EDGE_KINDS:
            raise ValueError(f"Unsupported context edge kind: {self.kind}")
        if self.source == self.target:
            raise ValueError("A context edge cannot point at its own source.")

    @property
    def key(self) -> tuple[str, str, str]:
        """Return the identity a repeated link must collapse onto."""

        return (self.source, self.target, self.kind)

    def to_dict(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "target": self.target,
            "kind": self.kind,
            "strength": round(self.strength, 6),
            "signals": {name: round(value, 6) for name, value in self.signals.items()},
            "updated_at": self.updated_at,
            "structural": self.structural,
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "ContextEdge":
        raw_signals = payload.get("signals") or {}
        return cls(
            source=_clean(payload.get("source")),
            target=_clean(payload.get("target")),
            kind=_clean(payload.get("kind")) or "relates_to",
            strength=float(payload.get("strength", 0.0) or 0.0),
            signals={
                str(name): float(value)
                for name, value in (
                    raw_signals.items() if isinstance(raw_signals, dict) else ()
                )
            },
            updated_at=_clean(payload.get("updated_at")),
            structural=bool(payload.get("structural", False)),
        )


# Edge endpoint rules: (allowed source kinds, allowed target kinds); `None` = any.
_EDGE_ENDPOINTS: dict[str, tuple[frozenset[str] | None, frozenset[str] | None]] = {
    "subtask_of": (frozenset({"topic"}), frozenset({"topic"})),
    "relates_to": (None, None),
    "blocked_by": (frozenset({"topic"}), frozenset({"topic", "job", "subagent"})),
    "depends_on": (frozenset({"topic"}), frozenset({"job", "subagent"})),
    "references": (None, None),
    # A handoff moves a job's notifications to another agent; the receiving end
    # lives in another graph, so only the source is checked here (G5).
    "handed_off_to": (frozenset({"job"}), None),
}
_CROSS_GRAPH_EDGE_KINDS = frozenset({"handed_off_to"})


# -- The graph ------------------------------------------------------------------


@dataclass(slots=True)
class ContextGraph:
    """Hold one agent's whole context graph."""

    nodes: dict[str, ContextNode] = field(default_factory=dict)
    edges: list[ContextEdge] = field(default_factory=list)
    # The ACTIVE leaf of the active path (today's active topic), or None when the
    # graph needs repair.
    focus_id: str | None = None
    # Exchange first_info_id -> claiming node id (§3.2).
    claims: dict[str, str] = field(default_factory=dict)
    decisions: list[TopicDecision] = field(default_factory=list)
    graph_version: int = CONTEXT_GRAPH_VERSION

    @property
    def root_id(self) -> str:
        """Return the fixed id of the prompt root."""

        return PROMPT_NODE_ID

    @classmethod
    def seeded(
        cls,
        *,
        at: str,
        title: str = "",
        root_topic: bool = False,
    ) -> "ContextGraph":
        """Return a graph holding the prompt root, and optionally `top_root`.

        `root_topic` seeds the degenerate policy of D6: one ACTIVE topic that never
        folds and whose open segment covers the whole transcript from its first
        message. The topic context engine seeds its own first topic instead.
        """

        root = PromptNode(
            node_id=PROMPT_NODE_ID,
            title=title,
            abstract="",
            status="active",
            created_at=at,
            updated_at=at,
            container_id=None,
        )
        graph = cls(nodes={PROMPT_NODE_ID: root})
        if root_topic:
            graph.nodes[ROOT_TOPIC_ID] = TopicNode(
                node_id=ROOT_TOPIC_ID,
                title=title,
                abstract="",
                status="active",
                created_at=at,
                updated_at=at,
                origin="root",
                segments=[TopicSegment()],
            )
            graph.focus_id = ROOT_TOPIC_ID
        return graph

    # -- Queries -----------------------------------------------------------------

    @property
    def root(self) -> ContextNode:
        return self.nodes[self.root_id]

    def focus_node(self) -> TopicNode | None:
        """Return the focused node when it is an ACTIVE topic, else None."""

        if self.focus_id is None:
            return None
        node = self.nodes.get(self.focus_id)
        if not isinstance(node, TopicNode) or node.status != "active":
            return None
        return node

    def compaction(self, scope_id: str | None = None) -> "CompactionNode | None":
        """Return one scope's compaction node, or None before its first compaction."""

        node = self.nodes.get(compaction_node_id(scope_id))
        return node if isinstance(node, CompactionNode) else None

    def topic(self, node_id: str | None) -> TopicNode | None:
        """Return the topic node under `node_id`, or None."""

        node = self.nodes.get(node_id) if node_id is not None else None
        return node if isinstance(node, TopicNode) else None

    def topics(self) -> list[TopicNode]:
        """Return every topic node, in insertion order."""

        return [node for node in self.nodes.values() if isinstance(node, TopicNode)]

    def children(self, node_id: str) -> list[ContextNode]:
        """Return the nodes directly contained by `node_id`, in insertion order."""

        return [node for node in self.nodes.values() if node.container_id == node_id]

    def container_chain(self, node_id: str) -> list[str]:
        """Return `node_id` and its containers up to the root, root last."""

        chain: list[str] = []
        current: str | None = node_id
        while current is not None:
            if current in chain:
                raise ValueError(f"Context containment cycle through '{current}'.")
            chain.append(current)
            node = self.nodes.get(current)
            if node is None:
                raise ValueError(f"Context node '{current}' does not exist.")
            current = node.container_id
        return chain

    def active_path(self) -> list[str]:
        """Return root -> ... -> focus, or just the root without a focus."""

        if self.focus_node() is None:
            return [self.root_id]
        return list(reversed(self.container_chain(str(self.focus_id))))

    def nodes_of_kind(self, kind: str) -> list[ContextNode]:
        return [node for node in self.nodes.values() if node.kind == kind]

    def edge(self, source: str, target: str, kind: str) -> ContextEdge | None:
        for candidate in self.edges:
            if candidate.key == (source, target, kind):
                return candidate
        return None

    def edges_touching(self, node_id: str) -> list[ContextEdge]:
        return [edge for edge in self.edges if node_id in (edge.source, edge.target)]

    def claimed_by(self, node_id: str) -> list[str]:
        """Return the exchange ids `node_id` claims, in insertion order."""

        return [info_id for info_id, owner in self.claims.items() if owner == node_id]

    # -- Validation --------------------------------------------------------------

    def validate(self, kinds: ContextNodeKindRegistry = CORE_KIND_REGISTRY) -> None:
        """Enforce every structural invariant that needs no transcript.

        A missing or inactive focus is *repairable* and does not raise.
        """

        if self.graph_version != CONTEXT_GRAPH_VERSION:
            raise ValueError(
                f"Unsupported context graph version: {self.graph_version}; "
                f"expected {CONTEXT_GRAPH_VERSION}."
            )
        root = self.nodes.get(self.root_id)
        if root is None or root.kind != "prompt":
            raise ValueError("A context graph requires its prompt root node.")
        if root.container_id is not None:
            raise ValueError("The prompt root cannot have a container.")
        for node in self.nodes.values():
            if node.node_id == self.root_id:
                continue
            if node.kind == "prompt":
                raise ValueError(f"Context graph holds a second prompt node: {node.node_id}")
            if node.container_id is None:
                raise ValueError(f"Context node '{node.node_id}' has no container.")
            container = self.nodes.get(node.container_id)
            if container is None:
                raise ValueError(
                    f"Context node '{node.node_id}' names a missing container: "
                    f"{node.container_id}"
                )
            if container.kind not in kinds.allowed_containers(node.kind):
                raise ValueError(
                    f"A {node.kind} node cannot be contained by a {container.kind} node "
                    f"('{node.node_id}' in '{container.node_id}')."
                )
            # Raises on a cycle; a tree reaches the root from every node.
            if self.container_chain(node.node_id)[-1] != self.root_id:
                raise ValueError(f"Context node '{node.node_id}' is not under the root.")

        topics = self.topics()
        active = [node for node in topics if node.status == "active"]
        if len(active) > 1:
            raise ValueError(
                "Context graph holds more than one active topic: "
                + ", ".join(sorted(node.node_id for node in active))
            )
        open_topics = [node for node in topics if node.open_segment is not None]
        if len(open_topics) > 1:
            raise ValueError(
                "Context graph holds more than one open segment: "
                + ", ".join(sorted(node.node_id for node in open_topics))
            )
        if self.focus_id is not None and self.focus_id not in self.nodes:
            raise ValueError(f"Context graph focus names a missing node: {self.focus_id}")
        if active and self.focus_id not in (None, active[0].node_id):
            raise ValueError(
                f"Context graph focus '{self.focus_id}' is not its active topic "
                f"'{active[0].node_id}'."
            )

        seen_edges: set[tuple[str, str, str]] = set()
        for edge in self.edges:
            sources, targets = _EDGE_ENDPOINTS[edge.kind]
            source = self.nodes.get(edge.source)
            if source is None:
                raise ValueError(f"Context edge references a missing node: {edge.source}")
            target = self.nodes.get(edge.target)
            if target is None and edge.kind not in _CROSS_GRAPH_EDGE_KINDS:
                raise ValueError(f"Context edge references a missing node: {edge.target}")
            if sources is not None and source.kind not in sources:
                raise ValueError(
                    f"A {edge.kind} edge cannot start at a {source.kind} node."
                )
            if targets is not None and target is not None and target.kind not in targets:
                raise ValueError(f"A {edge.kind} edge cannot end at a {target.kind} node.")
            if edge.key in seen_edges:
                raise ValueError(f"Duplicate context edge: {edge.key}")
            seen_edges.add(edge.key)

        for info_id, owner_id in self.claims.items():
            if not info_id.strip():
                raise ValueError("A context claim requires an exchange id.")
            owner = self.nodes.get(owner_id)
            if owner is None:
                raise ValueError(f"Exchange '{info_id}' is claimed by a missing node.")
            if not kinds.claims_exchanges(owner.kind):
                raise ValueError(
                    f"A {owner.kind} node cannot claim exchanges ('{info_id}')."
                )
            if owner.anchor == info_id:
                raise ValueError(
                    f"Node '{owner_id}' cannot claim its own anchor exchange '{info_id}'."
                )

    # -- Projection ----------------------------------------------------------------

    def to_dict(self) -> dict[str, Any]:
        """Convert the graph into a plain serializable dictionary."""

        return {
            "graph_version": self.graph_version,
            "focus_id": self.focus_id,
            "nodes": {node_id: node.to_dict() for node_id, node in self.nodes.items()},
            "edges": [edge.to_dict() for edge in self.edges],
            "claims": dict(self.claims),
            "decisions": [decision.to_dict() for decision in self.decisions],
        }

    @classmethod
    def from_dict(
        cls,
        payload: dict[str, Any],
        *,
        kinds: ContextNodeKindRegistry = CORE_KIND_REGISTRY,
    ) -> "ContextGraph":
        """Build and validate a graph from stored JSON data."""

        graph_version = int(payload.get("graph_version", CONTEXT_GRAPH_VERSION) or 0)
        raw_nodes = payload.get("nodes") or {}
        if not isinstance(raw_nodes, dict):
            raise ValueError("Context graph nodes must be an object.")
        if not all(isinstance(item, dict) for item in raw_nodes.values()):
            raise ValueError("Every context node must be an object.")
        nodes = {
            str(node_id): kinds.load_node(item, node_id=str(node_id))
            for node_id, item in raw_nodes.items()
        }
        raw_claims = payload.get("claims") or {}
        if not isinstance(raw_claims, dict):
            raise ValueError("Context graph claims must be an object.")
        graph = cls(
            nodes=nodes,
            edges=[
                ContextEdge.from_dict(item)
                for item in _dict_list(payload.get("edges"), field_name="edges")
            ],
            focus_id=_optional(payload.get("focus_id")),
            claims={str(key): _clean(value) for key, value in raw_claims.items()},
            decisions=[
                TopicDecision.from_dict(item)
                for item in _dict_list(payload.get("decisions"), field_name="decisions")
            ],
            graph_version=graph_version,
        )
        graph.validate(kinds)
        return graph


def validate_transcript_references(
    graph: ContextGraph,
    transcript_info_ids: list[str],
    tool_call_messages: Mapping[str, str] | None = None,
) -> None:
    """Reject references the agent's transcript cannot resolve.

    Topic segments must name known messages, run forwards, and never overlap.
    Anchors and claims name either a message or one tool call inside an assistant
    message (`tool_call_messages` maps each call id to its message id), and no
    item may be both an anchor and a claim.
    """

    position = {info_id: index for index, info_id in enumerate(transcript_info_ids)}
    reference_position = dict(position)
    for call_id, message_id in (tool_call_messages or {}).items():
        if message_id in position:
            reference_position[call_id] = position[message_id]
    total = len(transcript_info_ids)
    spans: list[tuple[int, int, str]] = []
    for node in graph.topics():
        for segment in node.segments:
            if segment.is_empty:
                if not segment.is_open:
                    raise ValueError(f"Topic '{node.node_id}' holds an empty sealed segment.")
                continue
            start = _position(position, segment.first_info_id, node.node_id)
            end = (
                total - 1
                if segment.is_open
                else _position(position, segment.last_info_id, node.node_id)
            )
            if end < start:
                raise ValueError(f"Topic '{node.node_id}' holds a segment that runs backwards.")
            spans.append((start, end, node.node_id))
    spans.sort()
    for (_, end, topic_id), (next_start, _, next_topic_id) in zip(
        spans, spans[1:], strict=False
    ):
        if next_start <= end:
            raise ValueError(
                f"Topic segments overlap between '{topic_id}' and '{next_topic_id}'."
            )

    anchors: dict[str, str] = {}
    for node in graph.nodes.values():
        anchor = node.anchor
        if anchor is None:
            continue
        _position(reference_position, anchor, node.node_id)
        if anchor in anchors:
            raise ValueError(
                f"Exchange '{anchor}' anchors both '{anchors[anchor]}' and '{node.node_id}'."
            )
        anchors[anchor] = node.node_id
    for info_id, owner_id in graph.claims.items():
        _position(reference_position, info_id, owner_id)
        if info_id in anchors:
            raise ValueError(
                f"Exchange '{info_id}' is both claimed by '{owner_id}' and anchors "
                f"'{anchors[info_id]}'."
            )


def _position(position: dict[str, int], info_id: str | None, node_id: str) -> int:
    """Return a referenced message's transcript index, or raise."""

    if info_id is None or info_id not in position:
        raise ValueError(f"Context node '{node_id}' references an unknown message: {info_id}")
    return position[info_id]


def tool_call_message_ids(messages: Iterable[Any]) -> dict[str, str]:
    """Map every tool-call id in a transcript onto its assistant message id.

    Accepts stored `MessageRecord`s (tool calls as dicts) and canonical messages
    (tool calls as records) alike, so validation and the lens share one rule.
    """

    owners: dict[str, str] = {}
    for message in messages:
        for call in getattr(message, "tool_calls", ()) or ():
            if isinstance(call, Mapping):
                raw_sys = call.get("sys") or {}
                call_id = str(raw_sys.get("info_id") or "") if isinstance(raw_sys, Mapping) else ""
            else:
                call_id = str(getattr(getattr(call, "sys", None), "info_id", "") or "")
            if call_id:
                owners[call_id] = message.sys.info_id
    return owners
