"""Output formatting layer: display-only adjustments to agent-authored text.

Every frontend passes agent text (final replies, mid-turn agent messages,
subagent messages) through :func:`format_agent_text` just before drawing it.
The layer changes only what the user *sees*: transcripts, session records,
history dumps, and context dumps keep the model's original characters.

The layer is an ordered pipeline of small, pure ``str -> str`` steps
(:data:`AGENT_TEXT_STEPS`). Add a future adjustment as one more named step;
keep each step idempotent so formatting twice changes nothing.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence

OutputFormatStep = Callable[[str], str]

# Characters common in model prose that classic Windows console fonts
# (Consolas, Lucida Console) have no glyph for, so the console draws a "?"
# box. Each folds to the nearest ASCII equivalent; zero-width marks with no
# visible meaning are removed. Characters those fonts do render (curly quotes,
# en/em dashes, ellipsis, arrows, the no-break space) are left alone.
CONSOLE_UNSUPPORTED_FOLDS: dict[str, str] = {
    "‐": "-",  # HYPHEN
    "‑": "-",  # NON-BREAKING HYPHEN
    "‒": "-",  # FIGURE DASH
    "⁃": "-",  # HYPHEN BULLET
    " ": " ",  # FIGURE SPACE
    " ": " ",  # PUNCTUATION SPACE
    " ": " ",  # THIN SPACE
    " ": " ",  # HAIR SPACE
    " ": " ",  # NARROW NO-BREAK SPACE
    "′": "'",  # PRIME
    "″": '"',  # DOUBLE PRIME
    "‧": "·",  # HYPHENATION POINT -> MIDDLE DOT
    "⇒": "=>",  # RIGHTWARDS DOUBLE ARROW
    "​": "",  # ZERO WIDTH SPACE
    "⁠": "",  # WORD JOINER
    "﻿": "",  # ZERO WIDTH NO-BREAK SPACE (BOM)
}

_CONSOLE_FOLD_TABLE = str.maketrans(CONSOLE_UNSUPPORTED_FOLDS)


def fold_console_unsupported(text: str) -> str:
    """Replace characters console fonts cannot draw with ASCII equivalents."""

    return text.translate(_CONSOLE_FOLD_TABLE)


AGENT_TEXT_STEPS: tuple[OutputFormatStep, ...] = (fold_console_unsupported,)


def format_text(text: str, steps: Sequence[OutputFormatStep]) -> str:
    """Apply ``steps`` to ``text`` in order."""

    for step in steps:
        text = step(text)
    return text


def format_agent_text(text: str) -> str:
    """Format one agent-authored text for display."""

    return format_text(text, AGENT_TEXT_STEPS)
