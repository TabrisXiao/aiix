"""Settings for the topic engine (`core.engine.topic_context_engine`).

These are workspace-level tuning values, not per-session behavior, so they are
deliberately kept out of `PERSISTED_CONFIG_KEYS`: a session stores only which engine
runs it (`agent.engine`), and every budget, weight, and threshold is resolved once at
composition and handed to the topic services.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

DEFAULT_EDGE_WEIGHTS: dict[str, float] = {
    "explicit": 0.5,
    "functional": 0.3,
    "lexical": 0.2,
}


def _float(value: Any, fallback: float) -> float:
    """Read one optional float setting."""

    try:
        return float(value)
    except (TypeError, ValueError):
        return fallback


def _int(value: Any, fallback: int) -> int:
    """Read one optional integer setting."""

    try:
        return int(value)
    except (TypeError, ValueError):
        return fallback


def _optional_name(value: Any) -> str | None:
    """Read one optional model-name override."""

    if value is None:
        return None
    text = str(value).strip()
    return text or None


@dataclass(slots=True, frozen=True)
class TopicPruneSettings:
    """Hold the archival thresholds applied by the curation sweep (§10.4)."""

    min_score: float = 0.2
    min_age_hours: float = 72.0
    min_edge: float = 0.25
    keep_min_topics: int = 8

    @classmethod
    def from_dict(cls, payload: dict[str, Any] | None) -> "TopicPruneSettings":
        """Build prune settings from one workspace config section."""

        values = payload if isinstance(payload, dict) else {}
        default = cls()
        return cls(
            min_score=_float(values.get("min_score"), default.min_score),
            min_age_hours=_float(values.get("min_age_hours"), default.min_age_hours),
            min_edge=_float(values.get("min_edge"), default.min_edge),
            keep_min_topics=_int(
                values.get("keep_min_topics"), default.keep_min_topics
            ),
        )


@dataclass(slots=True, frozen=True)
class TopicContextSettings:
    """Hold every tunable of the topic context frame with its shipped default."""

    # `None` means "the session model". Per decision Q1 that default *is* the
    # decision; the overrides remain purely as an escape hatch.
    classifier_model: str | None = None
    summarizer_model: str | None = None
    confidence_floor: float = 0.55
    rollback_horizon: int = 3
    index_max_entries: int = 24
    abstract_max_chars: int = 240
    topic_summary_budget: int = 2400
    classifier_tail_messages: int = 6
    results_window_turns: int = 6
    subdivide_threshold_chars: int = 120000
    subdivide_input_budget_chars: int = 60000
    subdivide_max_children: int = 6
    expand_thread_budget_chars: int = 24000
    # How many memory items a topic attaches when it becomes ACTIVE (G7).
    topic_memory_max_items: int = 3
    edge_weights: dict[str, float] = field(
        default_factory=lambda: dict(DEFAULT_EDGE_WEIGHTS)
    )
    edge_decay: float = 0.95
    edge_min_strength: float = 0.1
    score_decay: float = 0.97
    prune: TopicPruneSettings = field(default_factory=TopicPruneSettings)
    decision_log_limit: int = 50
    usage_log_limit: int = 20

    @classmethod
    def from_dict(cls, payload: dict[str, Any] | None) -> "TopicContextSettings":
        """Build the settings from `core.engine.topic_context_engine`."""

        values = payload if isinstance(payload, dict) else {}
        default = cls()
        raw_weights = values.get("edge_weights")
        weights = dict(DEFAULT_EDGE_WEIGHTS)
        if isinstance(raw_weights, dict):
            for name, weight in raw_weights.items():
                weights[str(name)] = _float(weight, weights.get(str(name), 0.0))
        raw_logs = values.get("log_limits")
        logs = raw_logs if isinstance(raw_logs, dict) else {}
        return cls(
            classifier_model=_optional_name(values.get("classifier_model")),
            summarizer_model=_optional_name(values.get("summarizer_model")),
            confidence_floor=_float(
                values.get("confidence_floor"), default.confidence_floor
            ),
            rollback_horizon=_int(
                values.get("rollback_horizon"), default.rollback_horizon
            ),
            index_max_entries=_int(
                values.get("index_max_entries"), default.index_max_entries
            ),
            abstract_max_chars=_int(
                values.get("abstract_max_chars"), default.abstract_max_chars
            ),
            topic_summary_budget=_int(
                values.get("topic_summary_budget"), default.topic_summary_budget
            ),
            classifier_tail_messages=_int(
                values.get("classifier_tail_messages"), default.classifier_tail_messages
            ),
            results_window_turns=_int(
                values.get("results_window_turns"), default.results_window_turns
            ),
            subdivide_threshold_chars=_int(
                values.get("subdivide_threshold_chars"),
                default.subdivide_threshold_chars,
            ),
            subdivide_input_budget_chars=_int(
                values.get("subdivide_input_budget_chars"),
                default.subdivide_input_budget_chars,
            ),
            subdivide_max_children=_int(
                values.get("subdivide_max_children"), default.subdivide_max_children
            ),
            expand_thread_budget_chars=_int(
                values.get("expand_thread_budget_chars"),
                default.expand_thread_budget_chars,
            ),
            topic_memory_max_items=_int(
                values.get("topic_memory_max_items"), default.topic_memory_max_items
            ),
            edge_weights=weights,
            edge_decay=_float(values.get("edge_decay"), default.edge_decay),
            edge_min_strength=_float(
                values.get("edge_min_strength"), default.edge_min_strength
            ),
            score_decay=_float(values.get("score_decay"), default.score_decay),
            prune=TopicPruneSettings.from_dict(values.get("prune")),
            decision_log_limit=_int(
                logs.get("decisions"), default.decision_log_limit
            ),
            usage_log_limit=_int(
                logs.get("usage_per_node"), default.usage_log_limit
            ),
        )
