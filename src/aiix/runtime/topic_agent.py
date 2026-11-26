"""The topic-mode agent engine (§7).

`TopicAgentRuntime` is a *runtime engine type*, not a new runtime kind. The
session host stays `agent`, so the orchestrator, registry, scheduler, router,
ports, and recovery are untouched; what differs is the turn semantics, which is
exactly the seam `AgentRuntimeModule(engine=…)` already exposes.

Everything the base class does — tool fan-out, confirmations, deferred
signatures, yields, drain-only turns, cancellation checkpoints, error paths — is
inherited verbatim. Only three hooks are overridden.
"""

from __future__ import annotations

import json
from typing import Any

from aiix.config.topic_context import TopicContextSettings
from aiix.domain.inference import CanonicalMessage
from aiix.domain.models import MessageRecord
from aiix.domain.topics import TopicSummary
from aiix.orchestration.topic_service import (
    SubdivisionChild,
    TopicService,
    TopicSubdivisionError,
)
from aiix.runtime.agent import AgentRuntime
from aiix.runtime.cancellation import CancellationToken
from aiix.runtime.context_compaction import TOPIC_STAGES, CompactionStage
from aiix.runtime.topic_classifier import (
    TopicClassification,
    TopicClassifier,
    TopicSubdivider,
    TopicSummarizer,
)
from aiix.runtime.topic_context import (
    TOPIC_FRAME_MARKER,
    TopicContextComposer,
    TopicContextFrame,
)
from aiix.runtime.tool_registry import ToolResult
from aiix.runtime.topic_tools import TopicTools


class TopicAgentRuntime(AgentRuntime):
    """Run one turn as classify → transition → persist → respond (§6.1)."""

    def __init__(
        self,
        *args: Any,
        topic_service: TopicService,
        classifier: TopicClassifier,
        summarizer: TopicSummarizer,
        subdivider: TopicSubdivider,
        composer: TopicContextComposer,
        settings: TopicContextSettings | None = None,
        **kwargs: Any,
    ) -> None:
        """Store the topic collaborators alongside the inherited dependencies."""

        self._topics = topic_service
        self._classifier = classifier
        self._summarizer = summarizer
        self._subdivider = subdivider
        self._composer = composer
        self._settings = settings or topic_service.settings
        # The turn currently being executed. A session host runs one operation at a
        # time, so this is per-turn scratch, not state that outlives the turn.
        self._active_turn_signature: str | None = None
        # Engines are minted per session host, so "this engine has not swept yet" is
        # exactly "this session has not been swept since it resumed" (§7.4). Curation
        # needs no runtime of its own at this scale: it runs inline here and at fold
        # time, both already inside locked session operations.
        self._swept_sessions: set[str] = set()
        # The topic each session last attached memory for. Memory is attached when
        # a topic becomes ACTIVE, not on every turn, so it stays fixed while the
        # topic is focused (D7, G7).
        self._memory_focus: dict[str, str] = {}
        super().__init__(*args, **kwargs)

    # -- Seam 1: classify before the input is persisted ------------------------

    def _ingest_input(
        self,
        *,
        session_id: str,
        runtime_id: str,
        user_message: str | None,
        input_role: str,
        input_origin: str,
        input_info_id: str | None,
        session_config: dict[str, object],
        turn_signature: str,
        cancellation: CancellationToken | None,
    ) -> MessageRecord | None:
        """Run stage 1, apply the transition, then persist through the base class.

        Repair runs first because this is the only path that can observe a graph
        left inconsistent by a crash, and it must not be a read-path write (§11.5).
        The transition is applied *before* the save so the save-hook assigns the
        incoming message to the topic stage 1 just chose (`D2`, `D3`).
        """

        self._active_turn_signature = turn_signature
        self._topics.repair_on_hydrate(session_id)
        if session_id not in self._swept_sessions:
            self._swept_sessions.add(session_id)
            self._topics.sweep(session_id)
        self._raise_if_cancelled(cancellation)

        if runtime_id == self._main_runtime_id(session_id):
            self._subdivide_if_oversized(
                session_id=session_id,
                session_config=session_config,
                turn_signature=turn_signature,
            )
            if user_message:
                self._classify_and_apply(
                    session_id=session_id,
                    user_message=user_message,
                    input_role=input_role,
                    input_origin=input_origin,
                    session_config=session_config,
                    turn_signature=turn_signature,
                )
            self._attach_focus_memory(session_id, session_config)
        return super()._ingest_input(
            session_id=session_id,
            runtime_id=runtime_id,
            user_message=user_message,
            input_role=input_role,
            input_origin=input_origin,
            input_info_id=input_info_id,
            session_config=session_config,
            turn_signature=turn_signature,
            cancellation=cancellation,
        )

    def _attach_focus_memory(
        self,
        session_id: str,
        session_config: dict[str, object],
    ) -> None:
        """Attach topic-related memory to a topic that just became ACTIVE (G7).

        Candidates are ranked lexically against the topic's title and abstract,
        spending no inference. Attachment failures degrade to no topic memory; they
        never fail a turn plain `AgentRuntime` would complete.
        """

        memory = self._context_engineer.memory_service
        if memory is None or not bool(session_config.get("enable_memory", True)):
            return
        state = self._topics.get_state(session_id)
        focus = state.focus_node() if state is not None else None
        if focus is None or self._memory_focus.get(session_id) == focus.node_id:
            return
        self._memory_focus[session_id] = focus.node_id
        from aiix.domain.memory import EXPERIENCE, KEY_INFO, TERMS
        from aiix.runtime.memory_tools import lexical_matches

        query = f"{focus.title} {focus.abstract}"
        candidates: list[tuple[str, str]] = []
        try:
            for memory_class in (KEY_INFO, EXPERIENCE, TERMS):
                items = memory.list_items(memory_class)
                for index in lexical_matches(query, items):
                    candidates.append((memory_class, items[index].key()))
            ranked = candidates[: self._settings.topic_memory_max_items]
            if ranked or focus.attachments.memory_refs:
                self._topics.attach_topic_memory(session_id, focus.node_id, ranked)
        except Exception:  # noqa: BLE001 - topic memory is optional context
            return

    def _main_runtime_id(self, session_id: str) -> str:
        """Return the session's main transcript runtime id."""

        return self._session_service.get_session(session_id).main_runtime_id

    def _classify_and_apply(
        self,
        *,
        session_id: str,
        user_message: str,
        input_role: str,
        input_origin: str,
        session_config: dict[str, object],
        turn_signature: str,
    ) -> None:
        """Classify one incoming message and apply the resulting transition."""

        session = self._session_service.get_session(session_id)
        state = session.main_context_graph()
        if state is None or state.focus_node() is None:
            return
        decision = self._classifier.classify(
            state=state,
            thread=self._topics.active_thread_records(session),
            user_message=user_message,
            session_config=dict(session_config),
            input_role=input_role,
            input_origin=input_origin,
            rollback_candidates=tuple(self._topics.rollback_candidates(state)),
        )
        self._apply(
            session_id=session_id,
            decision=decision,
            session_config=session_config,
            turn_signature=turn_signature,
        )

    def _apply(
        self,
        *,
        session_id: str,
        decision: TopicClassification,
        session_config: dict[str, object],
        turn_signature: str,
    ) -> None:
        """Turn one validated classification into a graph mutation (§6.3)."""

        if decision.action == "continue":
            self._topics.apply_continue(
                session_id,
                turn_signature=turn_signature,
                confidence=decision.confidence,
                source=decision.source,
                downgraded=decision.downgraded,
                note=decision.note,
            )
            return

        if decision.action == "rollback":
            try:
                self._topics.apply_rollback(
                    session_id,
                    mistaken_topic_id=str(decision.target_topic_id),
                    salvage=decision.salvage,
                    turn_signature=turn_signature,
                    confidence=decision.confidence,
                    source=decision.source,
                )
            except KeyError:
                self._topics.apply_continue(
                    session_id,
                    turn_signature=turn_signature,
                    confidence=decision.confidence,
                    source="policy",
                    downgraded=True,
                    note="the rollback target vanished before it could be applied",
                )
            return

        # PIVOT and RETURN both close the active topic, so both pay for the close
        # summary. A failure here degrades to a stale summary, never to a failed
        # turn (`T4`).
        close = self._close_summary(session_id, session_config)
        summary = None
        completion = "in_progress"
        exclusion_note = None
        candidates: tuple[dict[str, Any], ...] = ()
        if close is not None:
            summary = TopicSummary(
                goal=close.goal, approach=close.approach, results=close.results
            )
            completion = close.completion
            exclusion_note = close.exclusion_note
            candidates = close.candidate_memories

        if decision.action == "pivot":
            self._topics.apply_pivot(
                session_id,
                title=decision.title,
                abstract=decision.abstract,
                related=list(decision.related),
                summary=summary,
                completion=completion,
                turn_signature=turn_signature,
                confidence=decision.confidence,
                source=decision.source,
                candidate_memories=candidates,
                exclusion_note=exclusion_note,
            )
            return

        target_id = str(decision.target_topic_id)
        self._subdivide_if_oversized(
            session_id=session_id,
            session_config=session_config,
            turn_signature=turn_signature,
            topic_id=target_id,
        )
        target_id = self._resume_target(session_id, target_id, turn_signature)
        try:
            self._topics.apply_return(
                session_id,
                target_topic_id=target_id,
                summary=summary,
                completion=completion,
                turn_signature=turn_signature,
                confidence=decision.confidence,
                source=decision.source,
                candidate_memories=candidates,
                exclusion_note=exclusion_note,
            )
        except KeyError:
            self._topics.apply_continue(
                session_id,
                turn_signature=turn_signature,
                confidence=decision.confidence,
                source="policy",
                downgraded=True,
                note="the return target vanished before it could be applied",
            )

    def _resume_target(
        self,
        session_id: str,
        target_id: str,
        turn_signature: str,
    ) -> str:
        """Redirect a RETURN onto the child a just-applied subdivision named.

        The parent survives subdivision as the umbrella entry, so its continued
        presence proves nothing; what identifies the redirect is a `subdivide`
        decision from *this* turn that folded exactly this target (decision Q4).
        """

        state = self._topics.get_state(session_id)
        if state is None:
            return target_id
        partition = next(
            (
                item.partition
                for item in reversed(state.decisions)
                if item.action == "subdivide"
                and item.partition
                and item.folded == target_id
                and item.turn_signature == turn_signature
            ),
            None,
        )
        if not partition:
            return target_id
        resume_id = str(partition.get("resume_child_id") or "")
        return resume_id if state.topic(resume_id) is not None else target_id

    def _close_summary(
        self,
        session_id: str,
        session_config: dict[str, object],
    ):
        """Summarize the topic that is about to fold, or return `None` (§6.6)."""

        session = self._session_service.get_session(session_id)
        state = session.main_context_graph()
        active = state.focus_node() if state is not None else None
        if active is None:
            return None
        if not active.summary.is_empty and not active.summary.stale:
            # Re-folding a revisited node re-summarizes only when it is stale or
            # gained content, which is what makes summaries versioned rather than
            # rewritten on every pass.
            covered = self._topics.thread_indices(session, active.node_id)
            if not covered:
                return None
        return self._summarizer.summarize(
            node=active,
            thread=self._topics.thread_records(session, active.node_id),
            session_config=dict(session_config),
        )

    # -- Oversize subdivision (§6.7) -------------------------------------------

    def _subdivide_if_oversized(
        self,
        *,
        session_id: str,
        session_config: dict[str, object],
        turn_signature: str,
        topic_id: str | None = None,
    ) -> None:
        """Subdivide one oversized topic, or leave it be on any failure (`T4`)."""

        session = self._session_service.get_session(session_id)
        state = session.main_context_graph()
        if state is None:
            return
        target_id = topic_id or state.focus_id
        if not target_id or state.topic(target_id) is None:
            return
        if not self._topics.is_oversized(session, target_id):
            return
        node = state.nodes[target_id]
        proposal = self._subdivider.propose(
            node=node,
            thread=self._topics.thread_records(session, target_id),
            session_config=dict(session_config),
        )
        if proposal is None or not proposal.children:
            return
        children = [
            SubdivisionChild(
                label=child["label"],
                title=child["title"],
                abstract=child["abstract"],
                first_info_id=child["first_info_id"],
                last_info_id=child["last_info_id"],
            )
            for child in proposal.children
        ]
        resume_label = proposal.resume_child_id or children[-1].label
        try:
            self._topics.apply_subdivision(
                session_id,
                parent_id=target_id,
                children=children,
                resume_label=resume_label,
                parent_abstract=proposal.parent_abstract,
                turn_signature=turn_signature,
            )
        except (TopicSubdivisionError, KeyError):
            # An oversized thread is degraded behavior, not an error. The trigger
            # simply fires again next turn.
            return

    # -- Seam 2: the thread the model actually sees ----------------------------

    def _build_conversation(
        self,
        session_id: str,
        runtime_id: str,
    ) -> list[CanonicalMessage]:
        """Build the ACTIVE topic's thread instead of the whole transcript (§5.2)."""

        session = self._session_service.get_session(session_id)
        if runtime_id != session.main_runtime_id or session.main_context_graph() is None:
            return super()._build_conversation(session_id, runtime_id)
        records = self._composer.thread(session)
        return [self._message_record_to_model_message(record) for record in records]

    # -- Seam 3: the frame, re-read every iteration ----------------------------

    def _frame_for_iteration(
        self,
        *,
        session_id: str,
        runtime_id: str,
        turn_signature: str,
    ) -> TopicContextFrame | None:
        """Compose the frame fresh so mid-turn transitions are picked up (§7.2)."""

        session = self._session_service.get_session(session_id)
        if runtime_id != session.main_runtime_id:
            return None
        return self._composer.compose(session, turn_signature=turn_signature)

    def _compaction_stages(
        self, frame: TopicContextFrame | None
    ) -> tuple[CompactionStage, ...]:
        """Compact the expanded topic's thread like a linear one, then skim the graph.

        A frame-less inference (a subagent, an unseeded graph) is linear.
        """

        if frame is None:
            return super()._compaction_stages(frame)
        return TOPIC_STAGES

    def _after_tool_batch(
        self,
        *,
        session_id: str,
        runtime_id: str,
        tool_results: list[ToolResult],
    ) -> list[CanonicalMessage] | None:
        """Apply staged tool transitions and rebuild the thread (§8.3).

        The batch is already committed, so the assistant tool-call and its result
        sit complete inside the closing topic's final segment. Only then does the
        graph move, which is what leaves no dangling tool call on either side.
        """

        markers = [
            result.output[TOPIC_FRAME_MARKER]
            for result in tool_results
            if isinstance(result.output, dict)
            and isinstance(result.output.get(TOPIC_FRAME_MARKER), dict)
        ]
        if not markers:
            return None
        tools = TopicTools(self._topics)
        for marker in markers:
            try:
                tools.apply_marker(
                    session_id, marker, turn_signature=self._active_turn_signature
                )
            except KeyError:
                continue
        return self._build_conversation(session_id, runtime_id)

    # -- Bookkeeping -----------------------------------------------------------

    def run_message(self, *args: Any, **kwargs: Any):
        """Run one turn, then attribute expansions and sweep the graph (§10.3)."""

        result = super().run_message(*args, **kwargs)
        try:
            self._close_out_turn(result)
        except Exception:  # noqa: BLE001 - bookkeeping never fails a finished turn
            pass
        return result

    def _close_out_turn(self, result: Any) -> None:
        """Fill in use-attribution and run the fold-time curation sweep."""

        session_id = getattr(result, "session_id", "")
        turn_signature = getattr(result, "turn_signature", "")
        if not session_id or not turn_signature:
            return
        state = self._topics.get_state(session_id)
        if state is None:
            return
        evidence = self._turn_evidence(session_id, turn_signature, result)
        self._topics.attribute_expansions(
            session_id, turn_signature=turn_signature, evidence=evidence
        )
        if any(
            decision.turn_signature == turn_signature
            and decision.action in {"pivot", "return", "rollback", "subdivide"}
            for decision in state.decisions
        ):
            # The sweep runs at fold time, which is the only moment the index it
            # prunes actually changed.
            self._topics.sweep(session_id)

    def _turn_evidence(
        self,
        session_id: str,
        turn_signature: str,
        result: Any,
    ) -> str:
        """Collect this turn's assistant text and tool arguments for attribution."""

        parts = [str(getattr(result, "response_text", "") or "")]
        session = self._session_service.get_session(session_id)
        state = session.main_context_graph()
        if state is None:
            return "\n".join(parts)
        active = state.focus_node()
        if active is None:
            return "\n".join(parts)
        for record in self._topics.thread_records(session, active.node_id)[-12:]:
            if record.role == "agent":
                parts.append(record.content)
            for tool_call in record.tool_calls:
                parts.append(json.dumps(tool_call.get("arguments", {}), default=str))
        return "\n".join(parts)
