"""Shared text projection of the main agent's realized context usage."""

from __future__ import annotations


def compact_tokens(count: int) -> str:
    """Render a token count compactly: 850, 12.3k, 450k, 1.05M."""

    if count < 1_000:
        return str(count)
    if count < 100_000:
        return f"{count / 1_000:.1f}k".replace(".0k", "k")
    if count < 1_000_000:
        return f"{count // 1_000}k"
    return f"{count / 1_000_000:.2f}".rstrip("0").rstrip(".") + "M"


def context_status_label(tokens: object, window: object) -> str:
    """Describe the realized context: percent used, then used and left.

    `tokens` is the provider-reported prompt size of the main agent's last call,
    so it is the context after adapter translation, not a canonical estimate.
    Returns an empty string before any call has been measured.
    """

    if isinstance(tokens, bool) or not isinstance(tokens, int):
        return ""
    used = compact_tokens(tokens)
    if isinstance(window, bool) or not isinstance(window, int) or window <= 0:
        return f"ctx {used} used"
    percent = tokens / window * 100
    shown = f"{percent:.1f}" if percent < 10 else f"{percent:.0f}"
    left = compact_tokens(max(window - tokens, 0))
    return f"ctx {shown}% ({used} used, {left} left)"
