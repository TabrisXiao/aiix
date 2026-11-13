"""Topic behavior over the main agent's context graph.

`SessionService` owns the two primitives that touch storage (`get_context_graph`,
`mutate_context_graph`) plus the save-hook that assigns membership. Everything
*above* those — transitions, rollback salvage, subdivision, repair, scoring, edge
weighting, and the curation sweep — lives here, composed from those primitives and
holding no lock of its own.

Nothing in this module calls a model. Summaries and partitions are produced by the
runtime (`aiix.runtime.topic_classifier`) and handed in already parsed, so the
durable layer stays deterministic and replayable.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable, Iterable
from uuid import uuid4

from aiix.config.session_config import TOPIC_CONTEXT_ENGINE
from aiix.config.topic_context import TopicContextSettings
from aiix.domain.models import MessageRecord, SessionRecord
from aiix.domain.protocol import utc_now_iso
from aiix.domain.context_graph import ContextEdge, ContextGraph, MemoryRef, TopicNode
from aiix.domain.topics import (
    TOPIC_EDGE_KINDS,
    TopicCandidateMemory,
    TopicDecision,
    TopicSegment,
    TopicSummary,
    TopicUsageEntry,
    resolve_segment_indices,
)
from aiix.orchestration.session_service import SessionService

_TOKEN_PATTERN = re.compile(r"[a-z0-9]+")
_STOP_WORDS = frozenset(
    {
        "the", "a", "an", "and", "or", "of", "for", "to", "in", "on", "with",
        "this", "that", "it", "is", "are", "be", "was", "were", "as", "at",
        "by", "from", "we", "i", "you", "how", "what", "why", "topic", "work",
    }
)


class TopicSubdivisionError(ValueError):
    """Raised when a proposed partition cannot be applied to a topic."""


@dataclass(slots=True, frozen=True)
class FoldedTopic:
    """What a fold listener learns about one topic that just folded."""

    session_id: str
    topic_id: str
    title: str
    abstract: str
    goal: str = ""


@dataclass(slots=True, frozen=True)
class TopicTransition:
    """Describe one applied stage-1 or tool transition for the guidance block."""

    action: str
    active_topic_id: str
    previous_topic_id: str | None = None
    created_topic_id: str | None = None
    downgraded: bool = False
    confidence: float = 0.0
    related: tuple[dict[str, Any], ...] = ()
    note: str = ""


@dataclass(slots=True)
class SubdivisionChild:
    """One proposed child of an oversized topic."""

    label: str
    title: str
    abstract: str
    first_info_id: str
    last_info_id: str
    topic_id: str | None = None


@dataclass(slots=True, frozen=True)
class SubdivisionResult:
    """Describe an applied subdivision so the caller can narrate and resume."""

    parent_id: str
    child_ids: tuple[str, ...]
    resume_child_id: str
    partition: dict[str, Any] = field(default_factory=dict)


def _tokens(text: str) -> set[str]:
    """Return the significant lowercase tokens of one short text."""

    return {
        token
        for token in _TOKEN_PATTERN.findall(text.lower())
        if len(token) > 2 and token not in _STOP_WORDS
    }


def _parse_timestamp(value: str | None) -> datetime | None:
    """Parse one stored ISO timestamp, tolerating the trailing `Z`."""

    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None


class TopicService:
    """Own every rule that changes or reads the topic graph of a session."""

    def __init__(
        self,
        session_service: SessionService,
        settings: TopicContextSettings | None = None,
    ) -> None:
        """Store the session primitives and the workspace's topic settings."""

        self._sessions = session_service
        self._settings = settings or TopicContextSettings()
        self._fold_listener: Callable[[FoldedTopic], None] | None = None

    def set_fold_listener(self, listener: Callable[[FoldedTopic], None] | None) -> None:
        """Be told about each topic once its fold is committed.

        The listener runs after the topic-state write, never inside it, and its
        failures are swallowed: a fold must never fail because of what listens.
        """

        self._fold_listener = listener

    def _notify_folded(self, folded: list[FoldedTopic]) -> None:
        listener = self._fold_listener
        if listener is None:
            return
        for topic in folded:
            try:
                listener(topic)
            except Exception:  # noqa: BLE001
                continue

    @staticmethod
    def _folded(session: SessionRecord, node: TopicNode) -> FoldedTopic | None:
        """Describe a folded node, or `None` when it never held any message."""

        if not node.segments:
            return None
        return FoldedTopic(
            session_id=session.session_id,
            topic_id=node.node_id,
            title=node.title,
            abstract=node.abstract,
            goal=node.summary.goal,
        )

    @property
    def settings(self) -> TopicContextSettings:
        """Return the resolved workspace topic settings."""

        return self._settings

    # -- Reads -----------------------------------------------------------------

    def is_topic_session(self, session_id: str) -> bool:
        """Return whether one session runs the topic context engine."""

        return self._sessions.get_agent_engine(session_id) == TOPIC_CONTEXT_ENGINE

    def get_state(self, session_id: str) -> ContextGraph | None:
        """Return a read snapshot of one session's topic graph."""

        return self._sessions.get_context_graph(session_id)

    def get_session(self, session_id: str) -> SessionRecord:
        """Return the session record the graph is a view over."""

        return self._sessions.get_session(session_id)

    def main_messages(self, session: SessionRecord) -> list[MessageRecord]:
        """Return the session's main transcript in order."""

        return list(session.agents[session.main_runtime_id].messages)

    @staticmethod
    def _positions(messages: list[MessageRecord]) -> dict[str, int]:
        """Map each transcript information ID onto its ordinal position."""

        return {message.sys.info_id: index for index, message in enumerate(messages)}

    def thread_indices(self, session: SessionRecord, topic_id: str) -> list[int]:
        """Return the transcript indices one topic covers, in transcript order."""

        state = session.main_context_graph()
        node = state.topic(topic_id) if state is not None else None
        if node is None:
            return []
        messages = self.main_messages(session)
        return resolve_segment_indices(
            node.segments, self._positions(messages), len(messages)
        )

    def thread_records(
        self,
        session: SessionRecord,
        topic_id: str,
    ) -> list[MessageRecord]:
        """Return the messages one topic covers, in transcript order."""

        messages = self.main_messages(session)
        return [messages[index] for index in self.thread_indices(session, topic_id)]

    def uncovered_indices(self, session: SessionRecord) -> list[int]:
        """Return main-transcript indices no topic segment covers.

        Normally empty. It is non-empty for a legacy session just flipped to topic
        mode, and briefly across the crash window between a transition write and
        its message save.
        """

        state = session.main_context_graph()
        messages = self.main_messages(session)
        if state is None:
            return list(range(len(messages)))
        position = self._positions(messages)
        covered: set[int] = set()
        for node in state.topics():
            covered.update(
                resolve_segment_indices(node.segments, position, len(messages))
            )
        return [index for index in range(len(messages)) if index not in covered]

    def active_thread_records(self, session: SessionRecord) -> list[MessageRecord]:
        """Return the ACTIVE topic's thread plus any not-yet-covered tail (§5.2)."""

        state = session.main_context_graph()
        messages = self.main_messages(session)
        if state is None:
            return messages
        active = state.focus_node()
        indices = (
            set(self.thread_indices(session, active.node_id))
            if active is not None
            else set()
        )
        indices.update(self.uncovered_indices(session))
        return [messages[index] for index in sorted(indices)]

    def thread_chars(self, session: SessionRecord, topic_id: str) -> int:
        """Return the rough character size of one topic's thread."""

        return sum(
            len(record.content) for record in self.thread_records(session, topic_id)
        )

    def recent_result_topics(self, session: SessionRecord) -> list[TopicNode]:
        """Return topics closed recently that relate to the ACTIVE topic (§5.3).

        This is the "B's results arrive when you resume A" channel: a topic that
        folded inside the results window and shares an edge with the active topic
        contributes its full three-part summary to the next prompt.
        """

        state = session.main_context_graph()
        if state is None:
            return []
        active = state.focus_node()
        if active is None:
            return []
        window = self._settings.results_window_turns
        signatures: list[str | None] = []
        for decision in reversed(state.decisions):
            if decision.turn_signature not in signatures:
                signatures.append(decision.turn_signature)
            if len(signatures) >= window:
                break
        folded_ids: list[str] = []
        for decision in reversed(state.decisions):
            if decision.turn_signature not in signatures:
                continue
            if decision.folded and decision.folded not in folded_ids:
                folded_ids.append(decision.folded)
        results: list[TopicNode] = []
        for topic_id in folded_ids:
            node = state.topic(topic_id)
            if node is None or node.node_id == active.node_id:
                continue
            if node.status == "archived" or node.summary.is_empty:
                continue
            if not self._related(state, node.node_id, active.node_id):
                continue
            results.append(node)
        return results

    @staticmethod
    def _related(state: ContextGraph, first: str, second: str) -> bool:
        """Return whether two topics are joined by an edge in either direction."""

        return any(
            {edge.source, edge.target} == {first, second} for edge in state.edges
        )

    def index_entries(self, session: SessionRecord) -> tuple[list[TopicNode], int]:
        """Return the folded-topic index entries and the archived-topic count."""

        state = session.main_context_graph()
        if state is None:
            return [], 0
        active_id = state.focus_id
        archived = sum(
            1 for node in state.topics() if node.status == "archived"
        )
        candidates = [
            node
            for node in state.topics()
            if node.status == "folded" and node.node_id != active_id
        ]
        candidates.sort(
            key=lambda node: (-node.stats.weighted_reference_score, node.updated_at),
            reverse=False,
        )
        candidates.sort(
            key=lambda node: (node.stats.weighted_reference_score, node.updated_at),
            reverse=True,
        )
        return candidates[: self._settings.index_max_entries], archived

    # -- Seeding and repair ----------------------------------------------------

    def ensure_seeded(
        self,
        session_id: str,
        *,
        title: str,
        abstract: str = "",
        origin: str = "triage",
    ) -> str:
        """Seed topic #1 covering the transcript from its beginning (§11.1).

        Idempotent: a session that already holds a topic keeps it, so first-turn
        triage and hydrate-repair can both call this without coordinating.
        """

        created: list[str] = []

        def mutate(state: ContextGraph, session: SessionRecord) -> None:
            if state.topics():
                return
            node = self._new_node(
                state,
                title=title or "Session",
                abstract=abstract,
                origin=origin,
                status="active",
            )
            messages = self.main_messages(session)
            node.segments.append(
                TopicSegment(
                    first_info_id=messages[0].sys.info_id if messages else None,
                    last_info_id=None,
                )
            )
            state.nodes[node.node_id] = node
            state.focus_id = node.node_id
            created.append(node.node_id)

        state = self._sessions.mutate_context_graph(session_id, mutate)
        return created[0] if created else str(state.focus_id or "")

    def repair_on_hydrate(self, session_id: str) -> ContextGraph:
        """Apply the three idempotent repair rules of §11.5.

        Repair is a *write*, so it deliberately does not run inside `get_session`.
        The topic engine calls it once at the top of each turn: it is a no-op on a
        consistent graph and the only path that can observe an inconsistent one.
        """

        def mutate(state: ContextGraph, session: SessionRecord) -> None:
            messages = self.main_messages(session)
            if not state.topics():
                if not messages:
                    return
                node = self._new_node(
                    state,
                    title=session.title or "Session",
                    abstract="",
                    origin="recovery",
                    status="active",
                )
                node.segments.append(
                    TopicSegment(first_info_id=messages[0].sys.info_id)
                )
                state.nodes[node.node_id] = node
                state.focus_id = node.node_id
                self._append_decision(
                    state,
                    TopicDecision(
                        at=utc_now_iso(),
                        action="continue",
                        target=node.node_id,
                        source="policy",
                        note="seeded topic #1 on hydrate",
                    ),
                )
            # Rule 1: no ACTIVE node after a crash mid-transition. Reactivate the
            # most recently updated folded node with a fresh open segment.
            if state.focus_node() is None:
                revivable = [
                    node for node in state.topics() if node.status != "archived"
                ] or state.topics()
                target = max(revivable, key=lambda node: node.updated_at)
                target.status = "active"
                target.updated_at = utc_now_iso()
                if target.open_segment is None:
                    target.segments.append(TopicSegment())
                state.focus_id = target.node_id
                self._append_decision(
                    state,
                    TopicDecision(
                        at=utc_now_iso(),
                        action="return",
                        target=target.node_id,
                        source="policy",
                        note="reactivated on hydrate after an interrupted transition",
                    ),
                )
            # Rule 2 is deliberately empty: an ACTIVE node whose open segment is
            # still empty is the ordinary window between a transition write and the
            # message save that follows it, and it is harmless.
            #
            # Rule 3: messages no segment covers join the ACTIVE node.
            uncovered = self.uncovered_indices(session)
            if uncovered:
                active = state.focus_node()
                if active is not None:
                    self._absorb_indices(active, messages, uncovered)
                    active.summary.stale = not active.summary.is_empty
                    active.updated_at = utc_now_iso()

        return self._sessions.mutate_context_graph(session_id, mutate)

    @staticmethod
    def _absorb_indices(
        node: TopicNode,
        messages: list[MessageRecord],
        indices: list[int],
    ) -> None:
        """Attach contiguous runs of uncovered messages to one node's segments."""

        runs: list[list[int]] = []
        for index in indices:
            if runs and index == runs[-1][-1] + 1:
                runs[-1].append(index)
            else:
                runs.append([index])
        open_segment = node.open_segment
        for run in runs:
            reaches_end = run[-1] == len(messages) - 1
            if reaches_end and open_segment is not None:
                if open_segment.is_empty:
                    open_segment.first_info_id = messages[run[0]].sys.info_id
                continue
            node.segments.append(
                TopicSegment(
                    first_info_id=messages[run[0]].sys.info_id,
                    last_info_id=(
                        None if reaches_end else messages[run[-1]].sys.info_id
                    ),
                )
            )
        # Keep segments in transcript order with the open one last, so the "only the
        # final segment may be open" rule survives repair.
        sealed = [segment for segment in node.segments if not segment.is_open]
        opened = [segment for segment in node.segments if segment.is_open]
        order = {message.sys.info_id: index for index, message in enumerate(messages)}
        sealed.sort(key=lambda segment: order.get(str(segment.first_info_id), 0))
        node.segments = [*sealed, *opened[:1]]

    # -- Transitions -----------------------------------------------------------

    def apply_continue(
        self,
        session_id: str,
        *,
        turn_signature: str | None,
        confidence: float,
        source: str,
        downgraded: bool = False,
        note: str = "",
    ) -> TopicTransition:
        """Record a CONTINUE: no graph change, one decision-log entry (`T5`)."""

        outcome: list[TopicTransition] = []

        def mutate(state: ContextGraph, session: SessionRecord) -> None:
            active = state.focus_node()
            active_id = active.node_id if active is not None else ""
            self._append_decision(
                state,
                TopicDecision(
                    at=utc_now_iso(),
                    action="continue",
                    turn_signature=turn_signature,
                    target=active_id or None,
                    confidence=confidence,
                    source=source,
                    downgraded=downgraded,
                    note=note,
                ),
            )
            outcome.append(
                TopicTransition(
                    action="continue",
                    active_topic_id=active_id,
                    downgraded=downgraded,
                    confidence=confidence,
                    note=note,
                )
            )

        self._sessions.mutate_context_graph(session_id, mutate)
        return outcome[0]

    def apply_pivot(
        self,
        session_id: str,
        *,
        title: str,
        abstract: str,
        related: Iterable[dict[str, Any]] = (),
        summary: TopicSummary | None = None,
        completion: str = "in_progress",
        turn_signature: str | None = None,
        confidence: float = 0.0,
        source: str = "model",
        candidate_memories: Iterable[dict[str, Any]] = (),
        exclusion_note: str | None = None,
    ) -> TopicTransition:
        """Fold the ACTIVE topic and open a new one (§6.3 PIVOT)."""

        related = list(related)
        candidates = list(candidate_memories)
        outcome: list[TopicTransition] = []
        folded: list[FoldedTopic] = []

        def mutate(state: ContextGraph, session: SessionRecord) -> None:
            folded.clear()
            messages = self.main_messages(session)
            previous = state.focus_node()
            previous_id = previous.node_id if previous is not None else None
            if previous is not None:
                self._fold_node(
                    previous,
                    messages,
                    summary=summary,
                    completion=completion,
                    exclusion_note=exclusion_note,
                    candidate_memories=candidates,
                )
                description = self._folded(session, previous)
                if description is not None:
                    folded.append(description)
            node = self._new_node(
                state,
                title=title,
                abstract=abstract,
                origin="pivot",
                status="active",
            )
            node.segments.append(TopicSegment())
            state.nodes[node.node_id] = node
            state.focus_id = node.node_id
            applied = self._apply_related(state, node.node_id, related)
            self._append_decision(
                state,
                TopicDecision(
                    at=utc_now_iso(),
                    action="pivot",
                    turn_signature=turn_signature,
                    target=node.node_id,
                    folded=previous_id,
                    related=applied,
                    confidence=confidence,
                    source=source,
                ),
            )
            outcome.append(
                TopicTransition(
                    action="pivot",
                    active_topic_id=node.node_id,
                    previous_topic_id=previous_id,
                    created_topic_id=node.node_id,
                    confidence=confidence,
                    related=tuple(applied),
                )
            )

        self._sessions.mutate_context_graph(session_id, mutate)
        self._notify_folded(folded)
        return outcome[0]

    def apply_return(
        self,
        session_id: str,
        *,
        target_topic_id: str,
        summary: TopicSummary | None = None,
        completion: str = "in_progress",
        turn_signature: str | None = None,
        confidence: float = 0.0,
        source: str = "model",
        candidate_memories: Iterable[dict[str, Any]] = (),
        exclusion_note: str | None = None,
    ) -> TopicTransition:
        """Fold the ACTIVE topic and reactivate an earlier one (§6.3 RETURN)."""

        candidates = list(candidate_memories)
        outcome: list[TopicTransition] = []
        folded: list[FoldedTopic] = []

        def mutate(state: ContextGraph, session: SessionRecord) -> None:
            folded.clear()
            target = state.topic(target_topic_id)
            if target is None:
                raise KeyError(f"Unknown topic: {target_topic_id}")
            messages = self.main_messages(session)
            previous = state.focus_node()
            previous_id = previous.node_id if previous is not None else None
            if previous is not None and previous.node_id != target_topic_id:
                self._fold_node(
                    previous,
                    messages,
                    summary=summary,
                    completion=completion,
                    exclusion_note=exclusion_note,
                    candidate_memories=candidates,
                )
                description = self._folded(session, previous)
                if description is not None:
                    folded.append(description)
            target.status = "active"
            target.stats.revisit_count += 1
            target.stats.weighted_reference_score += 1.0
            target.updated_at = utc_now_iso()
            target.usage_log.append(
                TopicUsageEntry(
                    at=utc_now_iso(),
                    event="return",
                    trigger="resumed by a topic transition",
                    turn_signature=turn_signature,
                    used=True,
                )
            )
            self._trim_usage(target)
            if target.open_segment is None:
                target.segments.append(TopicSegment())
            state.focus_id = target.node_id
            if previous_id is not None and previous_id != target_topic_id:
                # B's results are about to be consumed by A.
                self._touch_edge(
                    state, previous_id, target_topic_id, "relates_to", "functional", 1.0
                )
            self._append_decision(
                state,
                TopicDecision(
                    at=utc_now_iso(),
                    action="return",
                    turn_signature=turn_signature,
                    target=target_topic_id,
                    folded=previous_id if previous_id != target_topic_id else None,
                    confidence=confidence,
                    source=source,
                ),
            )
            outcome.append(
                TopicTransition(
                    action="return",
                    active_topic_id=target_topic_id,
                    previous_topic_id=previous_id,
                    confidence=confidence,
                )
            )

        self._sessions.mutate_context_graph(session_id, mutate)
        self._notify_folded(folded)
        return outcome[0]

    def apply_rollback(
        self,
        session_id: str,
        *,
        mistaken_topic_id: str,
        salvage: bool = True,
        turn_signature: str | None = None,
        confidence: float = 0.0,
        source: str = "model",
    ) -> TopicTransition:
        """Undo a recent mis-classification (§6.3 ROLLBACK).

        The mistaken node's segments move to the topic it should have joined and the
        node itself is deleted with its edges. Because a node owns only *views*, no
        orphaned branch can survive this and no message is touched (`D1`, `T2`).
        """

        outcome: list[TopicTransition] = []

        def mutate(state: ContextGraph, session: SessionRecord) -> None:
            mistaken = state.topic(mistaken_topic_id)
            if mistaken is None:
                raise KeyError(f"Unknown topic: {mistaken_topic_id}")
            correct_id = self._rollback_correct_target(state, mistaken_topic_id)
            if correct_id is None:
                raise KeyError(
                    f"No topic to roll '{mistaken_topic_id}' back into."
                )
            correct = state.nodes[correct_id]
            messages = self.main_messages(session)
            if salvage:
                for segment in mistaken.segments:
                    if segment.is_empty:
                        continue
                    correct.segments.append(
                        TopicSegment(
                            first_info_id=segment.first_info_id,
                            last_info_id=segment.last_info_id,
                        )
                    )
                if not correct.summary.is_empty:
                    correct.summary.stale = True
            state.nodes.pop(mistaken_topic_id, None)
            state.edges = [
                edge
                for edge in state.edges
                if mistaken_topic_id not in {edge.source, edge.target}
            ]
            correct.status = "active"
            correct.updated_at = utc_now_iso()
            correct.segments = [
                segment for segment in correct.segments if not segment.is_empty
            ]
            self._absorb_indices(correct, messages, self.uncovered_indices(session))
            if correct.open_segment is None:
                correct.segments.append(TopicSegment())
            state.focus_id = correct_id
            self._append_decision(
                state,
                TopicDecision(
                    at=utc_now_iso(),
                    action="rollback",
                    turn_signature=turn_signature,
                    target=correct_id,
                    confidence=confidence,
                    source=source,
                    note=f"rolled back {mistaken_topic_id}",
                ),
            )
            outcome.append(
                TopicTransition(
                    action="rollback",
                    active_topic_id=correct_id,
                    previous_topic_id=mistaken_topic_id,
                    confidence=confidence,
                )
            )

        self._sessions.mutate_context_graph(session_id, mutate)
        return outcome[0]

    def rollback_candidates(self, state: ContextGraph) -> list[str]:
        """Return topic ids a ROLLBACK may target (`rollback_horizon`, §6.2)."""

        horizon = max(1, self._settings.rollback_horizon)
        candidates: list[str] = []
        for decision in reversed(state.decisions[-horizon:]):
            if decision.action in {"pivot", "return"} and decision.target:
                if state.topic(decision.target) is not None and decision.target not in candidates:
                    candidates.append(decision.target)
        return candidates

    def _rollback_correct_target(
        self,
        state: ContextGraph,
        mistaken_topic_id: str,
    ) -> str | None:
        """Return the topic a mistaken node's content should have joined."""

        for decision in reversed(state.decisions):
            if decision.target != mistaken_topic_id:
                continue
            if state.topic(decision.folded) is not None:
                return decision.folded
        remaining = [
            node
            for node in state.topics()
            if node.node_id != mistaken_topic_id and node.status != "archived"
        ]
        if not remaining:
            return None
        return max(remaining, key=lambda node: node.updated_at).topic_id

    # -- Folding used by the stage-2 tools -------------------------------------

    def fold_active_and_open(
        self,
        session_id: str,
        *,
        summary: TopicSummary,
        completion: str = "done",
        exclusion_note: str | None = None,
        candidate_memories: Iterable[dict[str, Any]] = (),
        turn_signature: str | None = None,
    ) -> TopicTransition:
        """Fold the ACTIVE topic with an agent-authored summary and open a fresh one."""

        return self.apply_pivot(
            session_id,
            title="New topic",
            abstract="",
            summary=summary,
            completion=completion,
            turn_signature=turn_signature,
            confidence=1.0,
            source="tool",
            candidate_memories=candidate_memories,
            exclusion_note=exclusion_note,
        )

    def note_expansion(
        self,
        session_id: str,
        *,
        topic_id: str,
        reason: str,
        turn_signature: str | None = None,
    ) -> None:
        """Log one `context_expand` retrieval against the expanded topic (§8.1)."""

        def mutate(state: ContextGraph, session: SessionRecord) -> None:
            node = state.topic(topic_id)
            if node is None:
                raise KeyError(f"Unknown topic: {topic_id}")
            node.stats.expansion_count += 1
            node.usage_log.append(
                TopicUsageEntry(
                    at=utc_now_iso(),
                    event="expand",
                    trigger=reason[:200],
                    turn_signature=turn_signature,
                )
            )
            self._trim_usage(node)
            node.updated_at = utc_now_iso()

        self._sessions.mutate_context_graph(session_id, mutate)

    def attribute_expansions(
        self,
        session_id: str,
        *,
        turn_signature: str,
        evidence: str,
    ) -> None:
        """Fill in each expansion's `used` flag at turn end (§10.3).

        A deliberately crude, zero-inference heuristic: an expansion counts as used
        when the turn's final text or later tool arguments mention the expanded
        topic's id or title tokens. The raw trigger stays in the log so a better
        attributor can rescore the same records later.
        """

        haystack = evidence.lower()
        haystack_tokens = _tokens(evidence)

        def mutate(state: ContextGraph, session: SessionRecord) -> None:
            for node in state.topics():
                title_tokens = _tokens(node.title)
                for entry in node.usage_log:
                    if entry.event != "expand" or entry.used is not None:
                        continue
                    if entry.turn_signature != turn_signature:
                        continue
                    used = node.node_id.lower() in haystack or bool(
                        title_tokens and title_tokens <= haystack_tokens
                    )
                    entry.used = used
                    node.stats.weighted_reference_score += 0.6 if used else 0.2
                    if used:
                        active = state.focus_node()
                        if active is not None and active.node_id != node.node_id:
                            self._touch_edge(
                                state,
                                active.node_id,
                                node.node_id,
                                "relates_to",
                                "functional",
                                1.0,
                            )

        self._sessions.mutate_context_graph(session_id, mutate)

    # -- Subdivision (§6.7) ----------------------------------------------------

    def is_oversized(self, session: SessionRecord, topic_id: str) -> bool:
        """Return whether a topic's thread has outgrown its budget."""

        return (
            self.thread_chars(session, topic_id)
            > self._settings.subdivide_threshold_chars
        )

    def apply_subdivision(
        self,
        session_id: str,
        *,
        parent_id: str,
        children: list[SubdivisionChild],
        resume_label: str,
        parent_abstract: str = "",
        turn_signature: str | None = None,
        source: str = "model",
    ) -> SubdivisionResult:
        """Regroup an oversized topic into a parent with subtopic children.

        Membership is re-sliced at whole-turn boundaries and nothing else moves
        (`T7`): the parent keeps its id, summary, score history, and outward edges,
        drops to zero segments, and folds into an umbrella index entry.
        """

        if len(children) < 2:
            raise TopicSubdivisionError("A subdivision needs at least two children.")
        if len(children) > self._settings.subdivide_max_children:
            raise TopicSubdivisionError(
                "A subdivision may not exceed "
                f"{self._settings.subdivide_max_children} children."
            )
        labels = [child.label for child in children]
        if len(set(labels)) != len(labels):
            raise TopicSubdivisionError("Subdivision child labels must be unique.")
        if resume_label not in labels:
            raise TopicSubdivisionError(
                f"resume_child_id '{resume_label}' names no proposed child."
            )
        outcome: list[SubdivisionResult] = []

        def mutate(state: ContextGraph, session: SessionRecord) -> None:
            parent = state.topic(parent_id)
            if parent is None:
                raise KeyError(f"Unknown topic: {parent_id}")
            messages = self.main_messages(session)
            position = self._positions(messages)
            parent_indices = set(
                resolve_segment_indices(parent.segments, position, len(messages))
            )
            if not parent_indices:
                raise TopicSubdivisionError(
                    f"Topic '{parent_id}' covers no messages to subdivide."
                )
            parent_was_active = parent.status == "active"
            parent_open = parent.open_segment is not None
            last_index = max(parent_indices)

            spans: list[tuple[SubdivisionChild, int, int]] = []
            for child in children:
                start = position.get(child.first_info_id)
                end = position.get(child.last_info_id)
                if start is None or end is None:
                    raise TopicSubdivisionError(
                        "A subdivision boundary names a message outside the transcript."
                    )
                if end < start:
                    raise TopicSubdivisionError(
                        "A subdivision child runs backwards."
                    )
                spans.append((child, start, end))
            spans.sort(key=lambda item: item[1])
            for (_, _, end), (_, next_start, _) in zip(spans, spans[1:], strict=False):
                if next_start <= end:
                    raise TopicSubdivisionError("Subdivision children overlap.")
            assigned = {
                index
                for _, start, end in spans
                for index in range(start, end + 1)
                if index in parent_indices
            }
            if assigned != parent_indices:
                raise TopicSubdivisionError(
                    "A subdivision must cover the parent's whole span."
                )

            created: list[str] = []
            partition_children: list[dict[str, Any]] = []
            label_to_id: dict[str, str] = {}
            for child, start, end in spans:
                node = self._new_node(
                    state,
                    title=child.title,
                    abstract=child.abstract,
                    origin="subdivide",
                    status="folded",
                    topic_id=child.topic_id,
                )
                covered = sorted(
                    index for index in range(start, end + 1) if index in parent_indices
                )
                node.segments = self._segments_for(covered, messages)
                node.summary.stale = True
                state.nodes[node.node_id] = node
                created.append(node.node_id)
                label_to_id[child.label] = node.node_id
                # Structural edges describe the graph's shape, so decay must never
                # erode them and pruning must never drop them.
                edge = self._touch_edge(
                    state, node.node_id, parent_id, "subtask_of", "explicit", 1.0
                )
                edge.structural = True
                edge.strength = 1.0
                partition_children.append(
                    {
                        "topic_id": node.node_id,
                        "label": child.label,
                        "title": child.title,
                        "abstract": child.abstract,
                        "first_info_id": messages[covered[0]].sys.info_id,
                        "last_info_id": messages[covered[-1]].sys.info_id,
                    }
                )

            parent.segments = []
            parent.status = "folded"
            if parent_abstract.strip():
                parent.abstract = parent_abstract.strip()[
                    : self._settings.abstract_max_chars
                ]
            parent.updated_at = utc_now_iso()

            resume_id = label_to_id[resume_label]
            tail_id = label_to_id[spans[-1][0].label]
            # Only an ACTIVE parent hands activation to a child. Subdividing a
            # *folded* topic — the RETURN trigger — leaves every child folded and
            # merely names where the return should land, because activating one
            # here would leave the session with two active topics (`T1`).
            activate_id = tail_id if parent_was_active else None
            if activate_id is not None:
                activated = state.nodes[activate_id]
                activated.status = "active"
                activated.updated_at = utc_now_iso()
                if parent_open and activated.segments and (
                    activated.segments[-1].last_info_id
                    == messages[last_index].sys.info_id
                ):
                    # The parent ran to the end of the transcript, so the child that
                    # inherits its tail inherits the open segment too.
                    activated.segments[-1].last_info_id = None
                if activated.open_segment is None:
                    activated.segments.append(TopicSegment())
                state.focus_id = activate_id

            partition = {
                "parent": parent_id,
                "parent_abstract": parent.abstract,
                "resume_child_id": resume_id,
                "activated_child_id": activate_id,
                "children": partition_children,
            }
            self._append_decision(
                state,
                TopicDecision(
                    at=utc_now_iso(),
                    action="subdivide",
                    turn_signature=turn_signature,
                    target=activate_id or resume_id,
                    folded=parent_id,
                    source=source,
                    confidence=1.0,
                    partition=partition,
                ),
            )
            outcome.append(
                SubdivisionResult(
                    parent_id=parent_id,
                    child_ids=tuple(created),
                    resume_child_id=activate_id or resume_id,
                    partition=partition,
                )
            )

        self._sessions.mutate_context_graph(session_id, mutate)
        return outcome[0]

    def replay_subdivision(
        self,
        session_id: str,
        partition: dict[str, Any],
        *,
        turn_signature: str | None = None,
    ) -> SubdivisionResult:
        """Reapply one recorded partition verbatim, without inference (§11.6)."""

        raw_children = partition.get("children", []) or []
        children = [
            SubdivisionChild(
                label=str(item.get("label") or item.get("topic_id")),
                title=str(item.get("title", "")),
                abstract=str(item.get("abstract", "")),
                first_info_id=str(item.get("first_info_id", "")),
                last_info_id=str(item.get("last_info_id", "")),
                topic_id=str(item["topic_id"]) if item.get("topic_id") else None,
            )
            for item in raw_children
            if isinstance(item, dict)
        ]
        resume_topic_id = str(partition.get("resume_child_id", ""))
        resume_label = next(
            (child.label for child in children if child.topic_id == resume_topic_id),
            children[-1].label if children else "",
        )
        return self.apply_subdivision(
            session_id,
            parent_id=str(partition.get("parent", "")),
            children=children,
            resume_label=resume_label,
            parent_abstract=str(partition.get("parent_abstract", "")),
            turn_signature=turn_signature,
            source="replay",
        )

    @staticmethod
    def _segments_for(
        indices: list[int],
        messages: list[MessageRecord],
    ) -> list[TopicSegment]:
        """Convert contiguous runs of transcript indices into sealed segments."""

        segments: list[TopicSegment] = []
        run: list[int] = []
        for index in indices:
            if run and index == run[-1] + 1:
                run.append(index)
                continue
            if run:
                segments.append(
                    TopicSegment(
                        first_info_id=messages[run[0]].sys.info_id,
                        last_info_id=messages[run[-1]].sys.info_id,
                    )
                )
            run = [index]
        if run:
            segments.append(
                TopicSegment(
                    first_info_id=messages[run[0]].sys.info_id,
                    last_info_id=messages[run[-1]].sys.info_id,
                )
            )
        return segments

    # -- Curation (§10.4) ------------------------------------------------------

    def sweep(self, session_id: str) -> ContextGraph:
        """Decay scores and edges, drop weak edges, and archive spent topics."""

        settings = self._settings

        def mutate(state: ContextGraph, session: SessionRecord) -> None:
            for node in state.topics():
                node.stats.weighted_reference_score *= settings.score_decay
            for edge in state.edges:
                if edge.structural:
                    continue
                edge.signals = {
                    name: value * settings.edge_decay
                    for name, value in edge.signals.items()
                }
                edge.strength = self._strength(edge.signals)
            state.edges = [
                edge
                for edge in state.edges
                if edge.structural or edge.strength >= settings.edge_min_strength
            ]
            self._archive_spent(state, session)

        return self._sessions.mutate_context_graph(session_id, mutate)

    def _archive_spent(self, state: ContextGraph, session: SessionRecord) -> None:
        """Apply the archival rules of §10.4 in their stated order."""

        settings = self._settings
        protected = {node.node_id for node in self.recent_result_topics(session)}
        if state.focus_id:
            protected.add(state.focus_id)
        now = datetime.now().astimezone()
        parents = {edge.target for edge in state.edges if edge.structural}
        children_of: dict[str, list[str]] = {}
        for edge in state.edges:
            if edge.structural:
                children_of.setdefault(edge.target, []).append(edge.source)

        def strongest_edge(topic_id: str) -> float:
            touching = state.edges_touching(topic_id)
            return max((edge.strength for edge in touching), default=0.0)

        for node in sorted(state.topics(), key=lambda item: item.updated_at):
            if node.status != "folded" or node.node_id in protected:
                continue
            live = [
                candidate
                for candidate in state.topics()
                if candidate.status != "archived"
            ]
            if len(live) <= settings.prune.keep_min_topics:
                return
            if node.completion != "done":
                continue
            if node.stats.weighted_reference_score >= settings.prune.min_score:
                continue
            if strongest_edge(node.node_id) > settings.prune.min_edge:
                continue
            updated = _parse_timestamp(node.updated_at)
            if updated is not None:
                age_hours = (now - updated).total_seconds() / 3600.0
                if age_hours < settings.prune.min_age_hours:
                    continue
            if node.node_id in parents and any(
                state.nodes[child].status != "archived"
                for child in children_of.get(node.node_id, [])
                if state.topic(child) is not None
            ):
                # A subdivision parent outlives its children: it is the umbrella
                # entry that makes them findable.
                continue
            node.status = "archived"
            node.updated_at = utc_now_iso()

    def collect_candidate_memories(
        self,
        session_id: str,
    ) -> list[tuple[str, TopicCandidateMemory]]:
        """Return every unpromoted candidate memory with its owning topic."""

        state = self.get_state(session_id)
        if state is None:
            return []
        return [
            (node.node_id, candidate)
            for node in state.topics()
            for candidate in node.candidate_memories
            if candidate.status == "candidate"
        ]

    def mark_candidate_memories(
        self,
        session_id: str,
        *,
        topic_id: str,
        status: str,
    ) -> None:
        """Record the outcome of validating one topic's candidate memories."""

        def mutate(state: ContextGraph, session: SessionRecord) -> None:
            node = state.topic(topic_id)
            if node is None:
                raise KeyError(f"Unknown topic: {topic_id}")
            for candidate in node.candidate_memories:
                if candidate.status == "candidate":
                    candidate.status = status

        self._sessions.mutate_context_graph(session_id, mutate)

    def promote_candidate_memories(
        self,
        session_id: str,
        memory_service: Any,
        *,
        topic_id: str | None = None,
    ) -> list[str]:
        """Promote fold-extracted candidates into memory and mark them promoted.

        Nothing is auto-committed: candidates accumulate on their node until this
        step runs, which is what "validated before promotion" means in practice
        (§11.2). Only candidates that actually reached storage are marked, so a
        rejected duplicate stays a candidate rather than silently disappearing.
        """

        promoted: list[str] = []
        for owner_id, candidate in self.collect_candidate_memories(session_id):
            if topic_id is not None and owner_id != topic_id:
                continue
            record = memory_service.promote_candidate_memory(
                session_id=session_id, content=candidate.content, kind=candidate.kind
            )
            if record is None:
                continue
            promoted.append(candidate.content)
            self.set_candidate_status(
                session_id,
                topic_id=owner_id,
                content=candidate.content,
                status="promoted",
            )
        return promoted

    def set_candidate_status(
        self,
        session_id: str,
        *,
        topic_id: str,
        content: str,
        status: str,
    ) -> None:
        """Record the outcome of one still-pending candidate memory."""

        def mutate(state: ContextGraph, session: SessionRecord) -> None:
            node = state.topic(topic_id)
            if node is None:
                return
            for item in node.candidate_memories:
                if item.status == "candidate" and item.content == content:
                    item.status = status

        self._sessions.mutate_context_graph(session_id, mutate)

    # -- Attachments (G6, G7) ----------------------------------------------------

    def attach_topic_memory(
        self,
        session_id: str,
        topic_id: str,
        candidates: Iterable[tuple[str, str]],
    ) -> list[str]:
        """Replace one topic's memory references with `(class, key)` candidates.

        The caller picks the candidates (lexically, spending no inference); this only
        records them, so a topic's memory is fixed while it is focused and the prompt
        stays byte-stable (D7). Returns the stored keys.
        """

        stored: list[str] = []

        def mutate(state: ContextGraph, session: SessionRecord) -> None:
            node = state.topic(topic_id)
            if node is None:
                raise KeyError(f"Unknown topic: {topic_id}")
            refs = []
            for memory_class, key in candidates:
                try:
                    refs.append(MemoryRef(memory_class, key))
                except ValueError:
                    continue
            node.attachments.memory_refs = refs[: self._settings.topic_memory_max_items]
            stored[:] = [ref.key for ref in node.attachments.memory_refs]

        self._sessions.mutate_context_graph(session_id, mutate)
        return stored

    def set_tool_overlay(
        self,
        session_id: str,
        topic_id: str,
        tools: Iterable[str] | None,
    ) -> None:
        """Narrow the tools a topic exposes while focused, or clear the overlay.

        The overlay is advisory data on the node; the context engineer applies it
        as a narrowing of the area's ceiling and the agent refuses any call outside
        what was advertised, so it can never widen what an agent may do.
        """

        def mutate(state: ContextGraph, session: SessionRecord) -> None:
            node = state.topic(topic_id)
            if node is None:
                raise KeyError(f"Unknown topic: {topic_id}")
            node.attachments.tool_overlay = (
                None if tools is None else sorted({str(name) for name in tools if str(name).strip()})
            )

        self._sessions.mutate_context_graph(session_id, mutate)

    # -- Internals -------------------------------------------------------------

    def _new_node(
        self,
        state: ContextGraph,
        *,
        title: str,
        abstract: str,
        origin: str,
        status: str,
        topic_id: str | None = None,
    ) -> TopicNode:
        """Mint one topic node with a session-unique identifier."""

        resolved_id = topic_id or f"top_{uuid4().hex[:6]}"
        while resolved_id in state.nodes:
            resolved_id = f"top_{uuid4().hex[:6]}"
        timestamp = utc_now_iso()
        return TopicNode(
            node_id=resolved_id,
            title=(title or "Untitled topic").strip()[:120],
            abstract=abstract.strip()[: self._settings.abstract_max_chars],
            status=status,
            created_at=timestamp,
            updated_at=timestamp,
            origin=origin,
        )

    def _fold_node(
        self,
        node: TopicNode,
        messages: list[MessageRecord],
        *,
        summary: TopicSummary | None,
        completion: str,
        exclusion_note: str | None,
        candidate_memories: list[dict[str, Any]],
    ) -> None:
        """Seal a node's open segment, fold it, and attach its close summary."""

        open_segment = node.open_segment
        if open_segment is not None:
            if open_segment.is_empty:
                node.segments = node.segments[:-1]
            elif messages:
                open_segment.last_info_id = messages[-1].sys.info_id
        node.status = "folded"
        node.completion = completion if completion in {"in_progress", "done"} else (
            node.completion
        )
        if summary is not None:
            budget = self._settings.topic_summary_budget
            node.summary = TopicSummary(
                goal=summary.goal[:budget],
                approach=summary.approach[:budget],
                results=summary.results[:budget],
                revision=node.summary.revision + 1,
                stale=False,
                updated_at=utc_now_iso(),
            )
        elif not node.summary.is_empty:
            node.summary.stale = True
        if exclusion_note:
            node.exclusion_note = exclusion_note.strip()[:240]
        for raw in candidate_memories:
            content = str(raw.get("content", "")).strip()
            if not content:
                continue
            kind = str(raw.get("kind", "fact")).strip() or "fact"
            try:
                node.candidate_memories.append(
                    TopicCandidateMemory(content=content, kind=kind)
                )
            except ValueError:
                node.candidate_memories.append(
                    TopicCandidateMemory(content=content, kind="fact")
                )
        node.updated_at = utc_now_iso()

    def _apply_related(
        self,
        state: ContextGraph,
        source_id: str,
        related: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """Create or strengthen the edges a classifier reported (§10.2)."""

        applied: list[dict[str, Any]] = []
        for item in related:
            target_id = str(item.get("topic_id", "")).strip()
            if not target_id or target_id == source_id or state.topic(target_id) is None:
                continue
            kind = str(item.get("kind", "relates_to")).strip() or "relates_to"
            try:
                edge = self._touch_edge(
                    state, source_id, target_id, kind, "explicit", 1.0
                )
            except ValueError:
                continue
            target = state.nodes[target_id]
            target.stats.weighted_reference_score += 0.1
            target.usage_log.append(
                TopicUsageEntry(
                    at=utc_now_iso(),
                    event="mention",
                    trigger="named as related by the classifier",
                )
            )
            self._trim_usage(target)
            applied.append(
                {"target": target_id, "kind": edge.kind, "strength": edge.strength}
            )
        return applied

    def _touch_edge(
        self,
        state: ContextGraph,
        source: str,
        target: str,
        kind: str,
        signal: str,
        amount: float,
    ) -> ContextEdge:
        """Increment one signal on an edge and re-derive its strength."""

        if kind not in TOPIC_EDGE_KINDS:
            # The graph accepts more edge kinds between other node kinds; between
            # two topics only these mean anything, so reject before the write.
            raise ValueError(f"Unsupported topic edge kind: {kind}")
        edge = state.edge(source, target, kind)
        if edge is None:
            edge = ContextEdge(source=source, target=target, kind=kind)
            state.edges.append(edge)
        edge.signals[signal] = edge.signals.get(signal, 0.0) + amount
        edge.signals.setdefault("lexical", 0.0)
        source_node = state.topic(source)
        target_node = state.topic(target)
        if source_node is not None and target_node is not None:
            edge.signals["lexical"] = self._lexical_similarity(
                f"{source_node.title} {source_node.abstract}",
                f"{target_node.title} {target_node.abstract}",
            )
        edge.strength = self._strength(edge.signals)
        edge.updated_at = utc_now_iso()
        return edge

    def _strength(self, signals: dict[str, float]) -> float:
        """Combine normalized signals into one 0..1 edge strength."""

        total = 0.0
        for name, weight in self._settings.edge_weights.items():
            value = float(signals.get(name, 0.0))
            if name == "lexical":
                normalized = max(0.0, min(1.0, value))
            else:
                # Saturating: repeated evidence keeps helping, with diminishing
                # returns, and one observation is never worth the whole weight.
                normalized = value / (value + 1.0) if value > 0 else 0.0
            total += weight * normalized
        return max(0.0, min(1.0, total))

    @staticmethod
    def _lexical_similarity(left: str, right: str) -> float:
        """Return stdlib-only token overlap between two abstracts (§10.1)."""

        left_tokens = _tokens(left)
        right_tokens = _tokens(right)
        if not left_tokens or not right_tokens:
            return 0.0
        overlap = len(left_tokens & right_tokens)
        if not overlap:
            return 0.0
        return overlap / math.sqrt(len(left_tokens) * len(right_tokens))

    def _append_decision(self, state: ContextGraph, decision: TopicDecision) -> None:
        """Append one decision to the bounded ring (`T5`)."""

        state.decisions.append(decision)
        limit = max(1, self._settings.decision_log_limit)
        if len(state.decisions) > limit:
            del state.decisions[: len(state.decisions) - limit]

    def _trim_usage(self, node: TopicNode) -> None:
        """Keep one node's usage log inside its bounded ring."""

        limit = max(1, self._settings.usage_log_limit)
        if len(node.usage_log) > limit:
            del node.usage_log[: len(node.usage_log) - limit]
