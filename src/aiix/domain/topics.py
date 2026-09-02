"""Durable topic-graph records for the topic context frame.

Topics partition the *main agent transcript of one session*. A topic never owns
messages: it owns ordered, non-overlapping **segments** -- views over the flat,
append-only transcript that already exists (`D1`). Folding, unfolding, rollback,
and subdivision are therefore metadata operations, and no message is ever
rewritten, re-parented, or deleted.

The records here are pure data plus their JSON projection. Every rule that needs
the transcript to evaluate (membership, repair, transitions, scoring) lives in
`aiix.orchestration.topic_service`; every rule that is structural and cheap
(status vocabularies, one open segment per node) is enforced here so a corrupt
record cannot enter memory.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

TOPIC_FRAME_VERSION = 1

TOPIC_STATUSES = frozenset({"active", "folded", "archived"})
TOPIC_COMPLETIONS = frozenset({"in_progress", "done"})
# Why the node exists. `triage` seeds a session's first topic, `subdivide` creates
# the children of an oversized one, and `recovery` marks a node reactivated by
# hydrate-repair rather than by a classifier decision.
TOPIC_ORIGINS = frozenset({"triage", "pivot", "return", "recovery", "subdivide"})
TOPIC_EDGE_KINDS = frozenset({"subtask_of", "relates_to", "blocked_by"})
TOPIC_ACTIONS = frozenset({"continue", "pivot", "return", "rollback", "subdivide"})
TOPIC_USAGE_EVENTS = frozenset({"expand", "return", "mention"})
TOPIC_MEMORY_KINDS = frozenset({"preference", "behavior", "fact"})


def _clean(value: Any) -> str:
    """Coerce one stored scalar into a stripped string."""

    return "" if value is None else str(value).strip()


def _optional(value: Any) -> str | None:
    """Coerce one optional stored scalar into a stripped string or None."""

    if value is None:
        return None
    text = str(value).strip()
    return text or None


@dataclass(slots=True)
class TopicSegment:
    """Own one contiguous view over the main transcript.

    `last_info_id is None` means "open through the current end of the transcript"
    and is legal only on the ACTIVE node's final segment. `first_info_id is None`
    additionally means the segment is *empty*: a node created by a transition whose
    incoming message has not been persisted yet. That window is expected -- the
    transition and the message save are two writes -- and is harmless.
    """

    first_info_id: str | None = None
    last_info_id: str | None = None

    @property
    def is_open(self) -> bool:
        """Return whether this segment runs to the end of the transcript."""

        return self.last_info_id is None

    @property
    def is_empty(self) -> bool:
        """Return whether this segment has not received its first message yet."""

        return self.first_info_id is None

    def to_dict(self) -> dict[str, Any]:
        """Convert the segment into a plain serializable dictionary."""

        return {"first_info_id": self.first_info_id, "last_info_id": self.last_info_id}

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "TopicSegment":
        """Build a segment from stored JSON data."""

        segment = cls(
            first_info_id=_optional(payload.get("first_info_id")),
            last_info_id=_optional(payload.get("last_info_id")),
        )
        if segment.first_info_id is None and segment.last_info_id is not None:
            raise ValueError("A sealed topic segment requires a first_info_id.")
        return segment


@dataclass(slots=True)
class TopicSummary:
    """Hold the three-part summary produced when a topic folds."""

    goal: str = ""
    approach: str = ""
    results: str = ""
    revision: int = 0
    stale: bool = False
    updated_at: str | None = None

    @property
    def is_empty(self) -> bool:
        """Return whether the topic has never been summarized."""

        return not (self.goal or self.approach or self.results)

    def to_dict(self) -> dict[str, Any]:
        """Convert the summary into a plain serializable dictionary."""

        return {
            "goal": self.goal,
            "approach": self.approach,
            "results": self.results,
            "revision": self.revision,
            "stale": self.stale,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "TopicSummary":
        """Build a summary from stored JSON data."""

        return cls(
            goal=str(payload.get("goal", "")),
            approach=str(payload.get("approach", "")),
            results=str(payload.get("results", "")),
            revision=int(payload.get("revision", 0) or 0),
            stale=bool(payload.get("stale", False)),
            updated_at=_optional(payload.get("updated_at")),
        )


@dataclass(slots=True)
class TopicStats:
    """Hold intrinsic node properties; relationships live on edges."""

    revisit_count: int = 0
    expansion_count: int = 0
    weighted_reference_score: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        """Convert the stats into a plain serializable dictionary."""

        return {
            "revisit_count": self.revisit_count,
            "expansion_count": self.expansion_count,
            "weighted_reference_score": round(self.weighted_reference_score, 6),
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "TopicStats":
        """Build node stats from stored JSON data."""

        return cls(
            revisit_count=int(payload.get("revisit_count", 0) or 0),
            expansion_count=int(payload.get("expansion_count", 0) or 0),
            weighted_reference_score=float(
                payload.get("weighted_reference_score", 0.0) or 0.0
            ),
        )


@dataclass(slots=True)
class TopicUsageEntry:
    """Record one retrieval of a folded topic and whether it was used."""

    at: str
    event: str
    trigger: str = ""
    turn_signature: str | None = None
    # `None` until use-attribution runs at turn end. The raw trigger is kept so a
    # better attributor can rescore the same log later.
    used: bool | None = None

    def __post_init__(self) -> None:
        if self.event not in TOPIC_USAGE_EVENTS:
            raise ValueError(f"Unsupported topic usage event: {self.event}")

    def to_dict(self) -> dict[str, Any]:
        """Convert the usage entry into a plain serializable dictionary."""

        return {
            "at": self.at,
            "turn_signature": self.turn_signature,
            "event": self.event,
            "trigger": self.trigger,
            "used": self.used,
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "TopicUsageEntry":
        """Build a usage entry from stored JSON data."""

        raw_used = payload.get("used")
        return cls(
            at=_clean(payload.get("at")),
            event=_clean(payload.get("event")),
            trigger=str(payload.get("trigger", "")),
            turn_signature=_optional(payload.get("turn_signature")),
            used=None if raw_used is None else bool(raw_used),
        )


@dataclass(slots=True)
class TopicCandidateMemory:
    """Hold one durable-memory candidate extracted at fold time."""

    content: str
    kind: str = "fact"
    status: str = "candidate"

    def __post_init__(self) -> None:
        if self.kind not in TOPIC_MEMORY_KINDS:
            raise ValueError(f"Unsupported candidate memory kind: {self.kind}")
        if self.status not in {"candidate", "promoted", "rejected"}:
            raise ValueError(f"Unsupported candidate memory status: {self.status}")

    def to_dict(self) -> dict[str, Any]:
        """Convert the candidate into a plain serializable dictionary."""

        return {"content": self.content, "kind": self.kind, "status": self.status}

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "TopicCandidateMemory":
        """Build a candidate memory from stored JSON data."""

        return cls(
            content=str(payload.get("content", "")),
            kind=_clean(payload.get("kind")) or "fact",
            status=_clean(payload.get("status")) or "candidate",
        )


@dataclass(slots=True)
class TopicNode:
    """Represent one topic: a titled, summarizable view over the transcript."""

    topic_id: str
    title: str
    abstract: str
    status: str
    created_at: str
    updated_at: str
    completion: str = "in_progress"
    origin: str = "pivot"
    segments: list[TopicSegment] = field(default_factory=list)
    summary: TopicSummary = field(default_factory=TopicSummary)
    stats: TopicStats = field(default_factory=TopicStats)
    usage_log: list[TopicUsageEntry] = field(default_factory=list)
    # Set when a direction was rejected; the one-liner that survives pruning.
    exclusion_note: str | None = None
    candidate_memories: list[TopicCandidateMemory] = field(default_factory=list)

    def __post_init__(self) -> None:
        if not self.topic_id.strip():
            raise ValueError("Topic node topic_id must not be empty.")
        if self.status not in TOPIC_STATUSES:
            raise ValueError(f"Unsupported topic status: {self.status}")
        if self.completion not in TOPIC_COMPLETIONS:
            raise ValueError(f"Unsupported topic completion: {self.completion}")
        if self.origin not in TOPIC_ORIGINS:
            raise ValueError(f"Unsupported topic origin: {self.origin}")
        for index, segment in enumerate(self.segments):
            if segment.is_open and index != len(self.segments) - 1:
                raise ValueError(
                    f"Topic '{self.topic_id}' holds an open segment before its last."
                )

    @property
    def open_segment(self) -> TopicSegment | None:
        """Return this node's trailing open segment when it has one."""

        if self.segments and self.segments[-1].is_open:
            return self.segments[-1]
        return None

    def to_dict(self) -> dict[str, Any]:
        """Convert the node into a plain serializable dictionary."""

        return {
            "topic_id": self.topic_id,
            "title": self.title,
            "abstract": self.abstract,
            "status": self.status,
            "completion": self.completion,
            "origin": self.origin,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "segments": [segment.to_dict() for segment in self.segments],
            "summary": self.summary.to_dict(),
            "stats": self.stats.to_dict(),
            "usage_log": [entry.to_dict() for entry in self.usage_log],
            "exclusion_note": self.exclusion_note,
            "candidate_memories": [item.to_dict() for item in self.candidate_memories],
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any], *, topic_id: str) -> "TopicNode":
        """Build a topic node from stored JSON data."""

        raw_segments = payload.get("segments", []) or []
        if not isinstance(raw_segments, list):
            raise ValueError("Topic segments must be an array.")
        raw_usage = payload.get("usage_log", []) or []
        if not isinstance(raw_usage, list):
            raise ValueError("Topic usage_log must be an array.")
        raw_candidates = payload.get("candidate_memories", []) or []
        if not isinstance(raw_candidates, list):
            raise ValueError("Topic candidate_memories must be an array.")
        raw_summary = payload.get("summary", {}) or {}
        raw_stats = payload.get("stats", {}) or {}
        return cls(
            topic_id=topic_id,
            title=str(payload.get("title", "")),
            abstract=str(payload.get("abstract", "")),
            status=_clean(payload.get("status")) or "folded",
            created_at=_clean(payload.get("created_at")),
            updated_at=_clean(payload.get("updated_at")),
            completion=_clean(payload.get("completion")) or "in_progress",
            origin=_clean(payload.get("origin")) or "pivot",
            segments=[
                TopicSegment.from_dict(item)
                for item in raw_segments
                if isinstance(item, dict)
            ],
            summary=TopicSummary.from_dict(
                raw_summary if isinstance(raw_summary, dict) else {}
            ),
            stats=TopicStats.from_dict(raw_stats if isinstance(raw_stats, dict) else {}),
            usage_log=[
                TopicUsageEntry.from_dict(item)
                for item in raw_usage
                if isinstance(item, dict)
            ],
            exclusion_note=_optional(payload.get("exclusion_note")),
            candidate_memories=[
                TopicCandidateMemory.from_dict(item)
                for item in raw_candidates
                if isinstance(item, dict)
            ],
        )


@dataclass(slots=True)
class TopicEdge:
    """Relate two topics directionally: source --kind--> target."""

    source: str
    target: str
    kind: str = "relates_to"
    strength: float = 0.0
    signals: dict[str, float] = field(default_factory=dict)
    updated_at: str = ""
    # Structural edges are created by subdivision and describe the graph's own
    # shape rather than an observed relationship, so decay must not erode them.
    structural: bool = False

    def __post_init__(self) -> None:
        if self.kind not in TOPIC_EDGE_KINDS:
            raise ValueError(f"Unsupported topic edge kind: {self.kind}")
        if self.source == self.target:
            raise ValueError("A topic edge cannot point at its own source.")

    @property
    def key(self) -> tuple[str, str, str]:
        """Return the identity a repeated link must collapse onto."""

        return (self.source, self.target, self.kind)

    def to_dict(self) -> dict[str, Any]:
        """Convert the edge into a plain serializable dictionary."""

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
    def from_dict(cls, payload: dict[str, Any]) -> "TopicEdge":
        """Build a topic edge from stored JSON data."""

        raw_signals = payload.get("signals", {}) or {}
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


@dataclass(slots=True)
class TopicDecision:
    """Record one stage-1 outcome so replay never re-runs classifier inference."""

    at: str
    action: str
    turn_signature: str | None = None
    input_info_id: str | None = None
    target: str | None = None
    # The topic this decision *closed*, when it closed one. It is what makes the
    # recent-results window a lookup rather than a reconstruction, and what tells
    # a rollback which topic the mistaken node's content should have joined.
    folded: str | None = None
    related: list[dict[str, Any]] = field(default_factory=list)
    confidence: float = 0.0
    source: str = "model"
    downgraded: bool = False
    # A `subdivide` decision stores its applied partition so replay can reapply it
    # verbatim: child ids, titles, segment boundaries, and `resume_child_id`.
    partition: dict[str, Any] | None = None
    note: str = ""

    def __post_init__(self) -> None:
        if self.action not in TOPIC_ACTIONS:
            raise ValueError(f"Unsupported topic decision action: {self.action}")
        if self.source not in {"model", "heuristic", "policy", "tool", "replay"}:
            raise ValueError(f"Unsupported topic decision source: {self.source}")

    def to_dict(self) -> dict[str, Any]:
        """Convert the decision into a plain serializable dictionary."""

        payload: dict[str, Any] = {
            "at": self.at,
            "turn_signature": self.turn_signature,
            "input_info_id": self.input_info_id,
            "action": self.action,
            "target": self.target,
            "folded": self.folded,
            "related": [dict(item) for item in self.related],
            "confidence": round(self.confidence, 4),
            "source": self.source,
            "downgraded": self.downgraded,
        }
        if self.partition is not None:
            payload["partition"] = dict(self.partition)
        if self.note:
            payload["note"] = self.note
        return payload

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "TopicDecision":
        """Build a decision entry from stored JSON data."""

        raw_related = payload.get("related", []) or []
        raw_partition = payload.get("partition")
        return cls(
            at=_clean(payload.get("at")),
            action=_clean(payload.get("action")),
            turn_signature=_optional(payload.get("turn_signature")),
            input_info_id=_optional(payload.get("input_info_id")),
            target=_optional(payload.get("target")),
            folded=_optional(payload.get("folded")),
            related=[dict(item) for item in raw_related if isinstance(item, dict)],
            confidence=float(payload.get("confidence", 0.0) or 0.0),
            source=_clean(payload.get("source")) or "model",
            downgraded=bool(payload.get("downgraded", False)),
            partition=dict(raw_partition) if isinstance(raw_partition, dict) else None,
            note=str(payload.get("note", "")),
        )


@dataclass(slots=True)
class TopicState:
    """Hold the whole topic graph for one session's main transcript."""

    active_topic_id: str | None = None
    nodes: dict[str, TopicNode] = field(default_factory=dict)
    edges: list[TopicEdge] = field(default_factory=list)
    decisions: list[TopicDecision] = field(default_factory=list)
    frame_version: int = TOPIC_FRAME_VERSION

    def active_node(self) -> TopicNode | None:
        """Return the ACTIVE node, or None when the graph needs repair."""

        if self.active_topic_id is None:
            return None
        node = self.nodes.get(self.active_topic_id)
        return node if node is not None and node.status == "active" else None

    def edge(self, source: str, target: str, kind: str) -> TopicEdge | None:
        """Return the single edge under one (source, target, kind) identity."""

        for candidate in self.edges:
            if candidate.key == (source, target, kind):
                return candidate
        return None

    def edges_touching(self, topic_id: str) -> list[TopicEdge]:
        """Return every edge with `topic_id` at either end."""

        return [
            edge
            for edge in self.edges
            if edge.source == topic_id or edge.target == topic_id
        ]

    def to_dict(self) -> dict[str, Any]:
        """Convert the topic state into a plain serializable dictionary."""

        return {
            "frame_version": self.frame_version,
            "active_topic_id": self.active_topic_id,
            "nodes": {topic_id: node.to_dict() for topic_id, node in self.nodes.items()},
            "edges": [edge.to_dict() for edge in self.edges],
            "decisions": [decision.to_dict() for decision in self.decisions],
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "TopicState":
        """Build the topic state from stored JSON data.

        Only *structural* corruption raises here. Anything hydrate-repair can fix
        idempotently -- a missing active node, uncovered transcript messages -- is
        left for `TopicService.repair_on_hydrate` (§11.5), so a crash mid-transition
        never makes a session unloadable.
        """

        frame_version = int(payload.get("frame_version", TOPIC_FRAME_VERSION) or 0)
        if frame_version != TOPIC_FRAME_VERSION:
            raise ValueError(
                f"Unsupported topic frame version: {frame_version}; "
                f"expected {TOPIC_FRAME_VERSION}."
            )
        raw_nodes = payload.get("nodes", {}) or {}
        if not isinstance(raw_nodes, dict):
            raise ValueError("Topic nodes must be an object.")
        nodes = {
            str(topic_id): TopicNode.from_dict(item, topic_id=str(topic_id))
            for topic_id, item in raw_nodes.items()
            if isinstance(item, dict)
        }
        if len(nodes) != len(raw_nodes):
            raise ValueError("Every topic node must be an object.")
        active_nodes = [node for node in nodes.values() if node.status == "active"]
        if len(active_nodes) > 1:
            raise ValueError(
                "Topic state holds more than one active node: "
                + ", ".join(sorted(node.topic_id for node in active_nodes))
            )
        open_nodes = [node for node in nodes.values() if node.open_segment is not None]
        if len(open_nodes) > 1:
            raise ValueError(
                "Topic state holds more than one open segment: "
                + ", ".join(sorted(node.topic_id for node in open_nodes))
            )
        raw_edges = payload.get("edges", []) or []
        if not isinstance(raw_edges, list):
            raise ValueError("Topic edges must be an array.")
        edges = [TopicEdge.from_dict(item) for item in raw_edges if isinstance(item, dict)]
        seen_edges: set[tuple[str, str, str]] = set()
        for edge in edges:
            if edge.source not in nodes or edge.target not in nodes:
                raise ValueError(
                    f"Topic edge references a missing node: {edge.source}->{edge.target}"
                )
            if edge.key in seen_edges:
                raise ValueError(f"Duplicate topic edge: {edge.key}")
            seen_edges.add(edge.key)
        raw_decisions = payload.get("decisions", []) or []
        if not isinstance(raw_decisions, list):
            raise ValueError("Topic decisions must be an array.")
        return cls(
            active_topic_id=_optional(payload.get("active_topic_id")),
            nodes=nodes,
            edges=edges,
            decisions=[
                TopicDecision.from_dict(item)
                for item in raw_decisions
                if isinstance(item, dict)
            ],
            frame_version=frame_version,
        )


def validate_segment_coverage(
    state: TopicState,
    transcript_info_ids: list[str],
) -> None:
    """Reject segments that cannot be resolved against the main transcript.

    Segments are views, so a segment naming an information ID the transcript does
    not hold, running backwards, or overlapping another node's is genuine
    corruption rather than something repair can reconcile (`T2`).
    """

    position = {info_id: index for index, info_id in enumerate(transcript_info_ids)}
    total = len(transcript_info_ids)
    spans: list[tuple[int, int, str]] = []
    for node in state.nodes.values():
        for segment in node.segments:
            if segment.is_empty:
                if not segment.is_open:
                    raise ValueError(
                        f"Topic '{node.topic_id}' holds an empty sealed segment."
                    )
                continue
            if segment.first_info_id not in position:
                raise ValueError(
                    f"Topic '{node.topic_id}' segment references an unknown message: "
                    f"{segment.first_info_id}"
                )
            start = position[segment.first_info_id]
            if segment.is_open:
                end = total - 1
            else:
                if segment.last_info_id not in position:
                    raise ValueError(
                        f"Topic '{node.topic_id}' segment references an unknown message: "
                        f"{segment.last_info_id}"
                    )
                end = position[segment.last_info_id]
            if end < start:
                raise ValueError(
                    f"Topic '{node.topic_id}' holds a segment that runs backwards."
                )
            spans.append((start, end, node.topic_id))
    spans.sort()
    for (start, end, topic_id), (next_start, _, next_topic_id) in zip(
        spans, spans[1:], strict=False
    ):
        if next_start <= end:
            raise ValueError(
                f"Topic segments overlap between '{topic_id}' and '{next_topic_id}'."
            )


def resolve_segment_indices(
    segments: list[TopicSegment],
    position: dict[str, int],
    total: int,
) -> list[int]:
    """Return the transcript indices one node's segments cover, in transcript order.

    Resolution sorts by transcript position rather than by segment order, which is
    what keeps rollback salvage honest: appending a mistaken node's segments to the
    correct node restores the original reading order for free (`D1`).
    """

    covered: set[int] = set()
    for segment in segments:
        if segment.is_empty:
            continue
        start = position.get(str(segment.first_info_id))
        if start is None:
            continue
        if segment.is_open:
            end = total - 1
        else:
            end = position.get(str(segment.last_info_id), start)
        for index in range(start, min(end, total - 1) + 1):
            covered.add(index)
    return sorted(covered)
