"""What a turn does when it reaches its iteration limit.

Reaching `max_iterations` is never a failure. The loop builds evidence from the
turn's tool calls:

- the iterations and tool calls spent in this turn;
- the most recent tool calls with their outcomes;
- identical calls repeated inside that window, and the current failure streak;
- the latest assistant text.

Then it decides:

- a subagent whose evidence `looks_stuck` stops at once with an `iteration_limit`
  result, and its parent main agent takes over;
- otherwise the agent gets one *self-check* inference offering only
  `request_more_iterations`. It either finishes now with its best answer, or asks.
  The request always asks the user first, showing the agent's reason and the
  system's evidence. Approval adds the configured cap to the budget and the same
  turn continues; rejection ends the turn as `iteration_limit`. There is no limit
  on how many times a turn may ask.
"""

from __future__ import annotations

import hashlib
import json
from collections import Counter
from dataclasses import dataclass, field
from typing import Any, Mapping

from aiix.runtime.tool_registry import ToolDefinition, ToolExecutionContext, ToolResult

# How many of the turn's latest tool calls the evidence describes.
RECENT_CALL_WINDOW = 12
# An identical call seen this often inside the window counts as repeated.
REPEAT_THRESHOLD = 3
# This many consecutive failed calls also marks the run as looking stuck.
FAILURE_STREAK_THRESHOLD = 3
_PREVIEW_CHARS = 160
_TEXT_CHARS = 600


@dataclass(slots=True, frozen=True)
class ToolTraceEntry:
    """One tool call made during a turn, reduced to what the evidence needs."""

    name: str
    arguments_digest: str
    arguments_preview: str
    success: bool
    error_preview: str = ""

    @classmethod
    def from_call(
        cls,
        name: str,
        arguments: Mapping[str, Any],
        *,
        success: bool,
        error: str | None = None,
    ) -> "ToolTraceEntry":
        """Reduce one call and its result to a comparable, bounded entry."""

        try:
            canonical = json.dumps(dict(arguments), sort_keys=True, ensure_ascii=True)
        except (TypeError, ValueError):
            canonical = repr(sorted(dict(arguments).items()))
        return cls(
            name=name,
            arguments_digest=hashlib.sha1(
                f"{name}\0{canonical}".encode("utf-8")
            ).hexdigest()[:16],
            arguments_preview=_clip(canonical, _PREVIEW_CHARS),
            success=bool(success),
            error_preview=_clip(error or "", _PREVIEW_CHARS),
        )


@dataclass(slots=True, frozen=True)
class RepeatedCall:
    """One identical call that recurs inside the evidence window."""

    name: str
    arguments_preview: str
    count: int
    failures: int


@dataclass(slots=True, frozen=True)
class IterationLimitReport:
    """What a turn hands its manager when it reaches the iteration limit."""

    iterations: int
    tool_calls: int
    recent_calls: tuple[ToolTraceEntry, ...] = ()
    repeated_calls: tuple[RepeatedCall, ...] = ()
    failure_streak: int = 0
    last_agent_text: str = ""
    looks_stuck: bool = False
    stuck_reasons: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, object]:
        """Return the JSON shape carried in reports and tool results."""

        return {
            "iterations": self.iterations,
            "tool_calls": self.tool_calls,
            "looks_stuck": self.looks_stuck,
            "stuck_reasons": list(self.stuck_reasons),
            "failure_streak": self.failure_streak,
            "repeated_calls": [
                {
                    "name": item.name,
                    "arguments": item.arguments_preview,
                    "count": item.count,
                    "failures": item.failures,
                }
                for item in self.repeated_calls
            ],
            "recent_calls": [
                {
                    "name": item.name,
                    "arguments": item.arguments_preview,
                    "success": item.success,
                    **({"error": item.error_preview} if item.error_preview else {}),
                }
                for item in self.recent_calls
            ],
            "last_agent_text": self.last_agent_text,
        }

    def render_text(self) -> str:
        """Render the evidence as plain text for a person reading a reply."""

        lines = [
            f"Iterations used: {self.iterations}; tool calls: {self.tool_calls}.",
        ]
        if self.looks_stuck:
            lines.append("Looks stuck: " + "; ".join(self.stuck_reasons) + ".")
        else:
            lines.append("No repeated-call loop or failure streak was detected.")
        if self.recent_calls:
            lines.append("Recent tool calls (oldest first):")
            for item in self.recent_calls:
                outcome = "ok" if item.success else f"failed: {item.error_preview or 'error'}"
                lines.append(f"- {item.name} {item.arguments_preview} -> {outcome}")
        if self.last_agent_text:
            lines.append(f"Latest agent note: {self.last_agent_text}")
        return "\n".join(lines)


def build_iteration_limit_report(
    trace: list[ToolTraceEntry],
    *,
    iterations: int,
    last_agent_text: str = "",
) -> IterationLimitReport:
    """Summarise a turn's tool trace into iteration-limit evidence."""

    recent = tuple(trace[-RECENT_CALL_WINDOW:])
    counts = Counter(entry.arguments_digest for entry in recent)
    repeated: list[RepeatedCall] = []
    seen: set[str] = set()
    for entry in recent:
        digest = entry.arguments_digest
        if counts[digest] < REPEAT_THRESHOLD or digest in seen:
            continue
        seen.add(digest)
        repeated.append(
            RepeatedCall(
                name=entry.name,
                arguments_preview=entry.arguments_preview,
                count=counts[digest],
                failures=sum(
                    1 for item in recent if item.arguments_digest == digest and not item.success
                ),
            )
        )
    streak = 0
    for entry in reversed(trace):
        if entry.success:
            break
        streak += 1

    reasons: list[str] = []
    for item in repeated:
        reasons.append(f"{item.name} repeated {item.count}x with identical arguments")
    if streak >= FAILURE_STREAK_THRESHOLD:
        reasons.append(f"last {streak} tool calls failed")
    if recent and len(recent) >= FAILURE_STREAK_THRESHOLD and not any(
        entry.success for entry in recent
    ):
        if streak < FAILURE_STREAK_THRESHOLD:
            reasons.append("no successful tool call in the recent window")
    return IterationLimitReport(
        iterations=iterations,
        tool_calls=len(trace),
        recent_calls=recent,
        repeated_calls=tuple(repeated),
        failure_streak=streak,
        last_agent_text=_clip(last_agent_text.strip(), _TEXT_CHARS),
        looks_stuck=bool(reasons),
        stuck_reasons=tuple(reasons),
    )


REQUEST_MORE_ITERATIONS_NAME = "request_more_iterations"

# Offered only in the self-check inference at the limit, never in ordinary ones.
# `requires_confirmation` makes every request the user's decision. The agent loop
# adds `extra_iterations` and `evidence` to the confirmed arguments.
REQUEST_MORE_ITERATIONS_DEFINITION = ToolDefinition(
    name=REQUEST_MORE_ITERATIONS_NAME,
    description=(
        "Ask the user to extend this turn's iteration budget. Call it only when the "
        "work is making real progress and more iterations are likely to finish it."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "reason": {
                "type": "string",
                "description": "Why more iterations are reasonable, judged honestly from the evidence.",
            },
            "remaining_work": {
                "type": "string",
                "description": "What is left to do and roughly how long it should take.",
            },
        },
        "required": ["reason", "remaining_work"],
    },
    requires_confirmation=True,
    concurrency_class="coordination",
    direct_callable=False,
    tool_group="local",
)


def execute_request_more_iterations(
    payload: dict[str, object], context: ToolExecutionContext
) -> ToolResult:
    """Record an approved request. The approval itself happened before this ran."""

    _ = context
    return ToolResult(
        tool_name=REQUEST_MORE_ITERATIONS_NAME,
        success=True,
        output={
            "approved": True,
            "extra_iterations": payload.get("extra_iterations"),
            "note": "The user approved more iterations; continue the work.",
        },
    )


def iteration_self_check_prompt(report: IterationLimitReport, step: int) -> str:
    """Return the note that opens the self-check inference at the limit."""

    return (
        f"Iteration limit reached ({report.iterations} iterations). Before doing "
        "anything else, check honestly whether more iterations are reasonable.\n\n"
        f"{report.render_text()}\n\n"
        "If you can finish now, reply with your final answer (partial results are "
        "fine; say what is left). If the work is progressing and more iterations "
        f"would likely complete it, call {REQUEST_MORE_ITERATIONS_NAME} with your "
        f"reason and the remaining work; the user decides, and approval adds {step} "
        "iterations. Do not request more if you are repeating the same failing "
        "steps."
    )


def _clip(text: str, limit: int) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 3] + "..."
