"""Compose the model-facing topic context frame (§5).

The composer never renders a provider prompt. It resolves the ACTIVE topic's
thread and hands `AgenticContextEngineer` the focused topic plus ordered `graph`
`PromptPart`s, so ACE stays the single prompt-producing boundary. The block bodies live here rather
than in `config/prompts/` on purpose: they are structured renderings of stored
data, like the workflow module's `render_context`, not free-form behavioral text.
"""

from __future__ import annotations

from dataclasses import dataclass

from aiix.config.topic_context import TopicContextSettings
from aiix.domain.context_graph import PromptPart
from aiix.domain.models import MessageRecord, SessionRecord
from aiix.domain.context_graph import ContextGraph, TopicNode
from aiix.orchestration.topic_service import TopicService

TOPIC_FRAME_MARKER = "topic_transition"


@dataclass(frozen=True, slots=True)
class TopicContextFrame:
    """Hold one inference's view of the topic graph."""

    active_topic_id: str
    thread_message_ids: tuple[str, ...]
    parts: tuple[PromptPart, ...]
    active_topic_title: str = ""


class TopicContextComposer:
    """Turn stored topic state into the thread and blocks for one inference."""

    def __init__(
        self,
        topic_service: TopicService,
        settings: TopicContextSettings | None = None,
    ) -> None:
        """Store the graph reader and the workspace's topic settings."""

        self._topics = topic_service
        self._settings = settings or topic_service.settings

    def thread(self, session: SessionRecord) -> list[MessageRecord]:
        """Return the messages visible to the ACTIVE topic (§5.2)."""

        return self._topics.active_thread_records(session)

    def compose(
        self,
        session: SessionRecord,
        turn_signature: str | None = None,
    ) -> TopicContextFrame | None:
        """Build the frame for one inference, or `None` for an unseeded graph."""

        state = session.main_context_graph()
        if state is None:
            return None
        active = state.focus_node()
        if active is None:
            return None
        thread = self.thread(session)
        parts: list[PromptPart] = []
        index_block = self._render_index(session)
        if index_block:
            parts.append(
                PromptPart(
                    kind="topic_index",
                    source=f"topics:{session.session_id}",
                    content=index_block,
                    section="graph",
                )
            )
        results_block = self._render_results(session)
        if results_block:
            parts.append(
                PromptPart(
                    kind="topic_results",
                    source=f"topics:{session.session_id}",
                    content=results_block,
                    section="graph",
                )
            )
        guidance_block = self._render_guidance(state, turn_signature)
        if guidance_block:
            parts.append(
                PromptPart(
                    kind="topic_guidance",
                    source=f"topics:{session.session_id}",
                    content=guidance_block,
                    section="graph",
                )
            )
        return TopicContextFrame(
            active_topic_id=active.node_id,
            thread_message_ids=tuple(record.sys.info_id for record in thread),
            parts=tuple(parts),
            active_topic_title=active.title,
        )

    # -- Block bodies ----------------------------------------------------------

    def _render_index(self, session: SessionRecord) -> str:
        """Render the folded-topic index the agent retrieves from."""

        entries, archived = self._topics.index_entries(session)
        if not entries and not archived:
            return ""
        lines = [
            "OTHER TOPICS (folded — retrieve with context_expand(node_id) only when "
            "needed):"
        ]
        for node in entries:
            lines.append(f"[{node.node_id}] {node.completion} — {self._headline(node)}")
        if archived:
            lines.append(f"(+{archived} archived topics not listed)")
        return "\n".join(lines)

    def _headline(self, node: TopicNode) -> str:
        """Render one index line's title and abstract within its budget."""

        abstract = node.abstract.strip()
        if not abstract and node.exclusion_note:
            abstract = node.exclusion_note.strip()
        if not abstract and not node.summary.is_empty:
            abstract = node.summary.goal.strip()
        abstract = abstract[: self._settings.abstract_max_chars]
        return f"{node.title}: {abstract}" if abstract else node.title

    def _render_results(self, session: SessionRecord) -> str:
        """Render full summaries of recently closed, related topics (§5.3)."""

        nodes = self._topics.recent_result_topics(session)
        if not nodes:
            return ""
        lines = ["RECENT TOPIC RESULTS (work that finished while this topic was folded):"]
        for node in nodes:
            lines.append(f"[{node.node_id}] {node.title} ({node.completion})")
            if node.summary.goal:
                lines.append(f"  goal: {node.summary.goal}")
            if node.summary.approach:
                lines.append(f"  approach: {node.summary.approach}")
            if node.summary.results:
                lines.append(f"  results: {node.summary.results}")
            if node.summary.stale:
                lines.append("  (this summary is stale; the topic gained content after it)")
        return "\n".join(lines)

    def _render_guidance(
        self,
        state: ContextGraph,
        turn_signature: str | None,
    ) -> str:
        """Render this turn's transition narration instruction (§5.3).

        Guidance is derived from the decision log rather than carried on the engine,
        which is what keeps both engines stateless across turns: the latest decision
        bearing this turn's signature *is* the turn's stage-1 outcome, and a mid-turn
        tool transition simply appends a newer one.
        """

        if turn_signature is None:
            return ""
        decision = next(
            (
                item
                for item in reversed(state.decisions)
                if item.turn_signature == turn_signature
            ),
            None,
        )
        if decision is None:
            return ""
        active = state.topic(str(decision.target)) if decision.target else None
        active_label = (
            f'[{active.node_id}] "{active.title}"' if active is not None else "this topic"
        )
        previous = state.topic(str(decision.folded)) if decision.folded else None
        previous_label = (
            f'[{previous.node_id}] "{previous.title}"'
            if previous is not None
            else "the previous topic"
        )
        narration = (
            "Open your reply with an explicit statement of the switch. Make it a "
            "statement the user can correct, never a question that waits for "
            "permission. If the user says this was not a topic change, do not argue; "
            "the next turn will fold it back."
        )

        if decision.action == "continue" and decision.downgraded:
            return (
                "TOPIC CONTEXT: this message may have started a new topic, but the "
                f"signal was weak (confidence {decision.confidence:.2f}), so you are "
                f"still in {active_label}. State that ambiguity explicitly in your "
                "reply — a correctable statement, not a question that gates the work."
            )
        if decision.action == "pivot":
            related = ", ".join(
                f"{item.get('kind', 'relates_to')} {item.get('target', '')}"
                for item in decision.related
            )
            related_note = f", related: {related}" if related else ""
            return (
                f"TOPIC CONTEXT: You just pivoted from {previous_label} to a new "
                f"topic {active_label} (confidence {decision.confidence:.2f}"
                f"{related_note}). {narration}"
            )
        if decision.action == "return":
            return (
                f"TOPIC CONTEXT: You just returned to {active_label}. Its full thread "
                "is restored above; anything finished while it was folded is in "
                f"RECENT TOPIC RESULTS. {narration}"
            )
        if decision.action == "rollback":
            return (
                "TOPIC CONTEXT: an earlier turn split this work into a separate topic "
                f"by mistake and that split has been undone — you are in {active_label} "
                "with the mistaken topic's messages folded back in. Acknowledge the "
                "correction briefly and carry on."
            )
        if decision.action == "subdivide":
            return (
                f"TOPIC CONTEXT: {previous_label} outgrew its budget and was split "
                f"into subtopics; you are continuing in {active_label}. State the split "
                "explicitly so the user knows where the earlier work went — it is "
                "folded, not lost, and context_expand still reaches it."
            )
        return ""
