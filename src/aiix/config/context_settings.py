"""Settings for the context size limit and compaction (`core.context`).

The limit is `limit_tokens` when set, otherwise `limit_ratio` of the model's
context window. A model with no known window and no `limit_tokens` has no limit.
A context over the limit is compacted down to `compaction_target_ratio` of the
limit, so one compaction buys room for many more inferences. These are
workspace-level values, not session data.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

DEFAULT_LIMIT_RATIO = 0.9
DEFAULT_COMPACTION_TARGET_RATIO = 0.6


def _ratio(value: Any, default: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 < value <= 1:
        return default
    return float(value)


@dataclass(slots=True, frozen=True)
class ContextLimitSettings:
    """Hold how the context size limit and the compaction target are derived."""

    limit_ratio: float = DEFAULT_LIMIT_RATIO
    limit_tokens: int | None = None
    compaction_target_ratio: float = DEFAULT_COMPACTION_TARGET_RATIO

    def limit_for(self, context_window: int | None) -> int | None:
        """Return the token limit for one model, or `None` when there is none."""

        if self.limit_tokens is not None:
            return self.limit_tokens
        if context_window is None:
            return None
        return max(int(context_window * self.limit_ratio), 1)

    def target_for(self, limit: int) -> int:
        """Return the size a compaction aims for under `limit`."""

        return max(int(limit * self.compaction_target_ratio), 1)

    @classmethod
    def from_dict(cls, payload: dict[str, Any] | None) -> "ContextLimitSettings":
        """Build settings from the `core.context` section; invalid values fall back."""

        source = payload if isinstance(payload, dict) else {}
        tokens = source.get("limit_tokens")
        if isinstance(tokens, bool) or not isinstance(tokens, int) or tokens <= 0:
            tokens = None
        return cls(
            limit_ratio=_ratio(source.get("limit_ratio"), DEFAULT_LIMIT_RATIO),
            limit_tokens=tokens,
            compaction_target_ratio=_ratio(
                source.get("compaction_target_ratio"), DEFAULT_COMPACTION_TARGET_RATIO
            ),
        )
