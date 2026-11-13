"""Stage-1 classification and the fold-time summarizer/subdivider (§6.2, §6.6, §6.7).

All three are modeled directly on `AgentTriageService`: the session model, a
tailored `internal/` prompt, strict JSON, and a safe fallback. `T4` is the rule
that shapes every failure path here — a classification or summarization failure
degrades to CONTINUE or a stale summary, and may never fail a turn that plain
`AgentRuntime` would have completed.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any

from aiix.config.prompt_collection import PromptCollection
from aiix.config.topic_context import TopicContextSettings
from aiix.domain.models import MessageRecord
from aiix.domain.context_graph import ContextGraph, TopicNode
from aiix.runtime.model_gateway import ModelGateway, ModelMessage

# A session with one topic has nothing to return to and nothing to roll back, so the
# only decision left is "is this a pivot?". Below this length the answer is
# overwhelmingly no -- an acknowledgement, a yes/no, a one-line follow-up -- and the
# inference is not worth spending. It is deliberately low: the cost of missing a
# genuine short pivot is a turn's delay, and the cost of classifying every "thanks"
# is paid on every session.
_PIVOT_LENGTH_FLOOR = 40
_CLASSIFIER_MESSAGE_CHARS = 600


@dataclass(slots=True, frozen=True)
class TopicClassification:
    """One stage-1 outcome, already validated against the live graph."""

    action: str
    confidence: float = 0.0
    source: str = "model"
    target_topic_id: str | None = None
    title: str = ""
    abstract: str = ""
    related: tuple[dict[str, Any], ...] = ()
    salvage: bool = True
    downgraded: bool = False
    note: str = ""


@dataclass(slots=True, frozen=True)
class TopicCloseSummary:
    """The three-part summary plus the bookkeeping a fold produces."""

    goal: str = ""
    approach: str = ""
    results: str = ""
    abstract: str = ""
    completion: str = "in_progress"
    exclusion_note: str | None = None
    candidate_memories: tuple[dict[str, Any], ...] = ()


@dataclass(slots=True, frozen=True)
class SubdivisionProposal:
    """A proposed partition of one oversized topic."""

    children: tuple[dict[str, str], ...] = ()
    resume_child_id: str = ""
    parent_abstract: str = ""


def extract_json_object(raw_content: str) -> dict[str, Any] | None:
    """Extract the first JSON object from a model response, or `None`."""

    stripped = raw_content.strip()
    if stripped.startswith("```"):
        fence = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", stripped, re.DOTALL)
        if fence:
            stripped = fence.group(1)
    candidate = stripped
    if not (candidate.startswith("{") and candidate.endswith("}")):
        match = re.search(r"(\{.*\})", stripped, re.DOTALL)
        if not match:
            return None
        candidate = match.group(1)
    try:
        payload = json.loads(candidate)
    except json.JSONDecodeError:
        return None
    return payload if isinstance(payload, dict) else None


def render_topic_index(state: ContextGraph, *, limit: int, abstract_chars: int) -> str:
    """Render the folded index the classifier chooses RETURN targets from."""

    active_id = state.focus_id
    entries = [
        node
        for node in state.topics()
        if node.status == "folded" and node.node_id != active_id
    ]
    entries.sort(
        key=lambda node: (node.stats.weighted_reference_score, node.updated_at),
        reverse=True,
    )
    if not entries:
        return "(no other topics yet)"
    return "\n".join(
        f"[{node.node_id}] {node.completion} — {node.title}: "
        f"{node.abstract.strip()[:abstract_chars]}"
        for node in entries[:limit]
    )


class _InternalInference:
    """Share the one gateway call every internal topic stage makes."""

    def __init__(
        self,
        model_gateway: ModelGateway,
        prompt_collection: PromptCollection | None = None,
    ) -> None:
        self._model_gateway = model_gateway
        self._prompts = prompt_collection or PromptCollection()

    def _complete(
        self,
        *,
        session_config: dict[str, Any],
        prompt_name: str,
        user_prompt: str,
        model_override: str | None,
    ) -> dict[str, Any] | None:
        """Run one strict-JSON internal inference, returning `None` on any failure."""

        config = dict(session_config)
        if model_override:
            config["model"] = model_override
            # The catalog resolves the adapter and credential for the override; the
            # session's own selectors describe a different model.
            config.pop("adapter_type", None)
            config.pop("credential_name", None)
        try:
            response = self._model_gateway.complete_for_session(
                session_config=config,
                messages=[ModelMessage(role="user", content=user_prompt)],
                tools=[],
                system_prompt=self._prompts.assemble_prompt_chain([prompt_name]),
            )
        except Exception:  # noqa: BLE001 - T4: never fail the turn over an internal call
            return None
        return extract_json_object(response.content or "")


class TopicClassifier(_InternalInference):
    """Decide CONTINUE / PIVOT / RETURN / ROLLBACK for one incoming message."""

    def __init__(
        self,
        model_gateway: ModelGateway,
        settings: TopicContextSettings | None = None,
        prompt_collection: PromptCollection | None = None,
    ) -> None:
        """Store the gateway, prompts, and the workspace's topic settings."""

        super().__init__(model_gateway, prompt_collection)
        self._settings = settings or TopicContextSettings()

    def classify(
        self,
        *,
        state: ContextGraph,
        thread: list[MessageRecord],
        user_message: str,
        session_config: dict[str, Any],
        input_role: str,
        input_origin: str,
        rollback_candidates: tuple[str, ...] = (),
    ) -> TopicClassification:
        """Return this turn's stage-1 outcome, spending at most one inference."""

        skip = self._skip_reason(
            state=state,
            user_message=user_message,
            input_role=input_role,
            input_origin=input_origin,
        )
        if skip is not None:
            return TopicClassification(
                action="continue", confidence=1.0, source="policy", note=skip
            )

        active = state.focus_node()
        payload = self._complete(
            session_config=session_config,
            prompt_name="internal/topic_router",
            user_prompt=self._user_prompt(
                state=state,
                active=active,
                thread=thread,
                user_message=user_message,
                rollback_candidates=rollback_candidates,
            ),
            model_override=self._settings.classifier_model,
        )
        if payload is None:
            return TopicClassification(
                action="continue",
                confidence=0.0,
                source="heuristic",
                note="the classifier was unavailable or returned unusable output",
            )
        return self._validate(payload, state, rollback_candidates)

    def _skip_reason(
        self,
        *,
        state: ContextGraph,
        user_message: str,
        input_role: str,
        input_origin: str,
    ) -> str | None:
        """Return why no inference is warranted for this input (§6.2)."""

        if input_role != "user" or input_origin != "user":
            # Workflow-driver inputs, subagent reports, and system notes are
            # continuations of the active topic by definition.
            return f"input origin '{input_origin}' continues the active topic"
        if len(state.topics()) < 2 and len(user_message) < _PIVOT_LENGTH_FLOOR:
            return "nothing to return to and the message is too short to pivot"
        return None

    def _user_prompt(
        self,
        *,
        state: ContextGraph,
        active: TopicNode | None,
        thread: list[MessageRecord],
        user_message: str,
        rollback_candidates: tuple[str, ...],
    ) -> str:
        """Render the classifier's single user message."""

        tail = thread[-max(1, self._settings.classifier_tail_messages) :]
        rendered_tail = "\n".join(
            f"- {record.role}/{record.origin}: "
            f"{record.content.strip()[:_CLASSIFIER_MESSAGE_CHARS]}"
            for record in tail
        )
        sections = [
            "Active topic:",
            (
                f"[{active.node_id}] {active.title}: {active.abstract}"
                if active is not None
                else "(none)"
            ),
            "",
            "Recent messages in the active topic:",
            rendered_tail or "(none)",
            "",
            "Other topics:",
            render_topic_index(
                state,
                limit=self._settings.index_max_entries,
                abstract_chars=self._settings.abstract_max_chars,
            ),
            "",
            "Topics a rollback may undo (created by the most recent transitions):",
            ", ".join(rollback_candidates) or "(none)",
            "",
            "New user message:",
            user_message.strip(),
        ]
        return "\n".join(sections)

    def _validate(
        self,
        payload: dict[str, Any],
        state: ContextGraph,
        rollback_candidates: tuple[str, ...],
    ) -> TopicClassification:
        """Turn raw classifier output into a decision the graph can apply."""

        action = str(payload.get("action", "")).strip().lower()
        try:
            confidence = float(payload.get("confidence", 0.0))
        except (TypeError, ValueError):
            confidence = 0.0
        confidence = max(0.0, min(1.0, confidence))
        target = payload.get("target_topic_id")
        target_id = str(target).strip() if isinstance(target, str) else ""
        related = tuple(
            {
                "topic_id": str(item.get("topic_id", "")).strip(),
                "kind": str(item.get("kind", "relates_to")).strip() or "relates_to",
            }
            for item in (payload.get("related") or [])
            if isinstance(item, dict) and str(item.get("topic_id", "")).strip()
        )

        if action == "rollback":
            if state.topic(target_id) is None or target_id not in rollback_candidates:
                return TopicClassification(
                    action="continue",
                    confidence=confidence,
                    source="model",
                    downgraded=True,
                    note="the rollback target is outside the correction horizon",
                )
            return TopicClassification(
                action="rollback",
                confidence=confidence,
                source="model",
                target_topic_id=target_id,
                salvage=bool(payload.get("salvage", True)),
            )

        if action == "return":
            if state.topic(target_id) is None:
                return TopicClassification(
                    action="continue",
                    confidence=confidence,
                    source="model",
                    downgraded=True,
                    note="the return target does not exist",
                )
            if confidence < self._settings.confidence_floor:
                return TopicClassification(
                    action="continue",
                    confidence=confidence,
                    source="model",
                    downgraded=True,
                    note=f"a return to {target_id} scored below the confidence floor",
                )
            return TopicClassification(
                action="return",
                confidence=confidence,
                source="model",
                target_topic_id=target_id,
                related=related,
            )

        if action == "pivot":
            raw_topic = payload.get("new_topic")
            new_topic = raw_topic if isinstance(raw_topic, dict) else {}
            title = str(new_topic.get("title", "")).strip()
            abstract = str(new_topic.get("abstract", "")).strip()
            if not title:
                return TopicClassification(
                    action="continue",
                    confidence=confidence,
                    source="model",
                    downgraded=True,
                    note="the proposed pivot had no title",
                )
            if confidence < self._settings.confidence_floor:
                return TopicClassification(
                    action="continue",
                    confidence=confidence,
                    source="model",
                    downgraded=True,
                    note=f"a pivot to '{title}' scored below the confidence floor",
                )
            return TopicClassification(
                action="pivot",
                confidence=confidence,
                source="model",
                title=title,
                abstract=abstract,
                related=related,
            )

        return TopicClassification(
            action="continue", confidence=confidence, source="model"
        )


class TopicSummarizer(_InternalInference):
    """Produce the three-part close summary when a topic folds (§6.6)."""

    def __init__(
        self,
        model_gateway: ModelGateway,
        settings: TopicContextSettings | None = None,
        prompt_collection: PromptCollection | None = None,
    ) -> None:
        """Store the gateway, prompts, and the workspace's topic settings."""

        super().__init__(model_gateway, prompt_collection)
        self._settings = settings or TopicContextSettings()

    def summarize(
        self,
        *,
        node: TopicNode,
        thread: list[MessageRecord],
        session_config: dict[str, Any],
    ) -> TopicCloseSummary | None:
        """Summarize one folding topic, or `None` so the caller keeps it stale."""

        if not thread:
            return None
        payload = self._complete(
            session_config=session_config,
            prompt_name="internal/topic_close",
            user_prompt=self._user_prompt(node, thread),
            model_override=self._settings.summarizer_model,
        )
        if payload is None:
            return None
        budget = self._settings.topic_summary_budget
        completion = str(payload.get("completion", "in_progress")).strip()
        exclusion = payload.get("exclusion_note")
        candidates = tuple(
            {
                "content": str(item.get("content", "")).strip(),
                "kind": str(item.get("kind", "fact")).strip() or "fact",
            }
            for item in (payload.get("candidate_memories") or [])
            if isinstance(item, dict) and str(item.get("content", "")).strip()
        )
        return TopicCloseSummary(
            goal=str(payload.get("goal", "")).strip()[:budget],
            approach=str(payload.get("approach", "")).strip()[:budget],
            results=str(payload.get("results", "")).strip()[:budget],
            abstract=str(payload.get("abstract", "")).strip()[
                : self._settings.abstract_max_chars
            ],
            completion=completion if completion in {"in_progress", "done"} else "in_progress",
            exclusion_note=(
                str(exclusion).strip()[:240]
                if isinstance(exclusion, str) and exclusion.strip()
                else None
            ),
            candidate_memories=candidates,
        )

    def _user_prompt(self, node: TopicNode, thread: list[MessageRecord]) -> str:
        """Render the folding topic's thread, truncated tail-first to budget."""

        budget = max(2000, self._settings.topic_summary_budget * 4)
        lines: list[str] = []
        used = 0
        for record in reversed(thread):
            rendered = (
                f"- {record.role}/{record.origin}: {record.content.strip()[:2000]}"
            )
            if used + len(rendered) > budget:
                break
            lines.append(rendered)
            used += len(rendered)
        lines.reverse()
        return "\n".join(
            [
                f"Topic: {node.title}",
                f"Abstract: {node.abstract}",
                "",
                "Thread (oldest first, truncated):",
                *lines,
            ]
        )


class TopicSubdivider(_InternalInference):
    """Regroup an oversized topic into subtopic children (§6.7)."""

    def __init__(
        self,
        model_gateway: ModelGateway,
        settings: TopicContextSettings | None = None,
        prompt_collection: PromptCollection | None = None,
    ) -> None:
        """Store the gateway, prompts, and the workspace's topic settings."""

        super().__init__(model_gateway, prompt_collection)
        self._settings = settings or TopicContextSettings()

    def propose(
        self,
        *,
        node: TopicNode,
        thread: list[MessageRecord],
        session_config: dict[str, Any],
    ) -> SubdivisionProposal | None:
        """Propose a partition, or `None` to leave the oversized node as-is (`T4`)."""

        if len(thread) < 2:
            return None
        payload = self._complete(
            session_config=session_config,
            prompt_name="internal/topic_subdivide",
            user_prompt=self._user_prompt(node, thread),
            model_override=self._settings.summarizer_model,
        )
        if payload is None:
            return None
        children = tuple(
            {
                "label": str(item.get("child_id", "")).strip(),
                "title": str(item.get("title", "")).strip(),
                "abstract": str(item.get("abstract", "")).strip(),
                "first_info_id": str(item.get("first_info_id", "")).strip(),
                "last_info_id": str(item.get("last_info_id", "")).strip(),
            }
            for item in (payload.get("children") or [])
            if isinstance(item, dict)
        )
        if not all(
            child["label"] and child["title"] and child["first_info_id"]
            and child["last_info_id"]
            for child in children
        ):
            return None
        return SubdivisionProposal(
            children=children,
            resume_child_id=str(payload.get("resume_child_id", "")).strip(),
            parent_abstract=str(payload.get("parent_abstract", "")).strip(),
        )

    def _user_prompt(self, node: TopicNode, thread: list[MessageRecord]) -> str:
        """Render the elided thread every item of which is anchored by its info_id.

        User messages survive in full, assistant text is truncated, and tool results
        are dropped: boundaries may only fall between whole persisted turns, so the
        model needs the shape of the conversation rather than its bulk.
        """

        budget = self._settings.subdivide_input_budget_chars
        lines: list[str] = []
        used = 0
        for record in thread:
            if record.kind == "tool_result":
                continue
            if record.role == "user" and record.origin == "user":
                body = record.content.strip()
            else:
                body = record.content.strip()[:300]
            rendered = f"[{record.sys.info_id}] {record.role}/{record.origin}: {body}"
            if used + len(rendered) > budget:
                break
            lines.append(rendered)
            used += len(rendered)
        return "\n".join(
            [
                f"Topic: {node.title}",
                f"Abstract: {node.abstract}",
                f"Maximum children: {self._settings.subdivide_max_children}",
                "",
                "Thread anchors (oldest first):",
                *lines,
            ]
        )
