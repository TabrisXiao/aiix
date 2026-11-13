"""Leaf records and vocabularies of topic nodes.

A topic is a `TopicNode` in the agent's context graph (`aiix.domain.context_graph`).
It never owns messages: it owns ordered, non-overlapping **segments** -- views over
the flat, append-only transcript that already exists (`D1`). Folding, unfolding,
rollback, and subdivision are therefore metadata operations, and no message is ever
rewritten, re-parented, or deleted.

The records here are pure data plus their JSON projection. Every rule that needs
the transcript to evaluate (membership, repair, transitions, scoring) lives in
`aiix.orchestration.topic_service`.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

TOPIC_STATUSES = frozenset({"active", "folded", "archived"})
TOPIC_COMPLETIONS = frozenset({"in_progress", "done"})
# Why the node exists. `triage` seeds a session's first topic, `subdivide` creates
# the children of an oversized one, and `recovery` marks a node reactivated by
# hydrate-repair rather than by a classifier decision.
# `root` is the single never-folding topic of the degenerate graph policy (D6):
# every normal-engine main agent and every subagent runs in it.
TOPIC_ORIGINS = frozenset({"triage", "pivot", "return", "recovery", "subdivide", "root"})
# The semantic edge kinds a topic may hold to another topic; the graph accepts more
# kinds between other node kinds.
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
