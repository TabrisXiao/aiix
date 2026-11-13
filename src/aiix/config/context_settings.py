"""Settings for the context size limit (`core.context`).

The limit is `limit_tokens` when set, otherwise `limit_ratio` of the model's
context window. A model with no known window and no `limit_tokens` has no limit.
These are workspace-level values, not session data.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

DEFAULT_LIMIT_RATIO = 0.9


@dataclass(slots=True, frozen=True)
class ContextLimitSettings:
    """Hold how the context size limit is derived."""

    limit_ratio: float = DEFAULT_LIMIT_RATIO
    limit_tokens: int | None = None

    def limit_for(self, context_window: int | None) -> int | None:
        """Return the token limit for one model, or `None` when there is none."""

        if self.limit_tokens is not None:
            return self.limit_tokens
        if context_window is None:
            return None
        return max(int(context_window * self.limit_ratio), 1)

    @classmethod
    def from_dict(cls, payload: dict[str, Any] | None) -> "ContextLimitSettings":
        """Build settings from the `core.context` section; invalid values fall back."""

        source = payload if isinstance(payload, dict) else {}
        ratio = source.get("limit_ratio", DEFAULT_LIMIT_RATIO)
        if isinstance(ratio, bool) or not isinstance(ratio, (int, float)) or not 0 < ratio <= 1:
            ratio = DEFAULT_LIMIT_RATIO
        tokens = source.get("limit_tokens")
        if isinstance(tokens, bool) or not isinstance(tokens, int) or tokens <= 0:
            tokens = None
        return cls(limit_ratio=float(ratio), limit_tokens=tokens)
