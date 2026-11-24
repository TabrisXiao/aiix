"""Keep every inference within the context size limit by compacting (G11).

A context under the limit is sent exactly as the lens built it. Over the limit the
only remedy is compaction; the lens never folds by size. Compaction runs
automatically, before the model call that would exceed the limit, and shrinks the
context to the compaction target (a fraction of the limit) so it is not needed
again for many inferences.

Compaction is durable. Its result is the agent's `CompactionNode`, which names the
last message the summary covers and the tool results it shortened. The transcript
is never changed; `apply_compaction` re-derives the compacted message list from it
at every inference, so the context stays byte-stable between compactions (D7).

A compaction runs at most three steps, stopping as soon as the context fits the
target:

1. Old tool results — those before the current turn — longer than
   `TOOL_SUMMARY_MAX_CHARS` are replaced by short summaries, oldest first.
2. The oldest whole stretch of conversation before the current turn is replaced
   by one summary that merges the previous summary with the stretch. A cut only
   falls on a user message with every earlier tool call answered, so a call and
   its result are never split.
3. As a last resort, the current turn's own tool results are shortened too, all
   but the latest batch. That breaks the turn's byte-stability, but it is better
   than failing the turn.

Summaries come from the session's own model. A summarizer call that fails falls
back to a mechanical digest, so compaction never fails a turn; only a context that
cannot fit even then raises `ContextLimitExceeded`.

Sizes are estimated at four characters per token over the projected request
(system prompt, messages with their tool calls, and tool definitions), because no
tokenizer is available provider-neutrally. Each agent's estimate is calibrated by
the prompt size the provider reported for its last call.

This compaction serves the plain engine's linear conversation. The topic engine's
active-topic view needs its own method and is not compacted yet.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace

from aiix.config.context_settings import ContextLimitSettings
from aiix.domain.context_graph import (
    COMPACTION_NODE_ID,
    PROMPT_NODE_ID,
    CompactionNode,
    ContextGraph,
    JobNode,
    PromptPart,
    SubagentNode,
)
from aiix.domain.context_snapshot import ContextSnapshot
from aiix.domain.inference import CanonicalMessage
from aiix.runtime.topic_classifier import extract_json_object

CHARS_PER_TOKEN = 4
TOOL_SUMMARY_MAX_CHARS = 600
TOOL_SUMMARY_PREFIX = "[compacted tool result] "
SUMMARY_PART_KIND = "compaction_summary"
TOOL_RESULTS_PROMPT = "internal/compaction_tool_results"
SUMMARY_PROMPT = "internal/compaction_summary"

# What one summarizer input may show of a single message.
_TOOL_RESULT_INPUT_CHARS = 6000
_MESSAGE_INPUT_CHARS = 4000
_DIGEST_LINE_CHARS = 300
_SUMMARY_MAX_CHARS = 16000
_SUMMARY_MIN_CHARS = 2000
_MAX_SUMMARY_PASSES = 3
# The calibration ratio is clamped so one odd measurement cannot swing the limit.
_MIN_CALIBRATION = 0.5
_MAX_CALIBRATION = 4.0

# (prompt name, user prompt) -> the model's text, or None when the call failed.
Summarizer = Callable[[str, str], "str | None"]


class ContextLimitExceeded(RuntimeError):
    """Raised when even a full compaction cannot fit the context under the limit."""


def _chars_to_tokens(chars: int) -> int:
    return -(-chars // CHARS_PER_TOKEN)


def _message_chars(message: CanonicalMessage) -> int:
    chars = len(message.content)
    for call in message.tool_calls:
        chars += len(call.name) + len(json.dumps(dict(call.arguments), default=str))
    return chars


def estimate_snapshot_tokens(snapshot: ContextSnapshot) -> int:
    """Estimate the projected request's size in tokens, uncalibrated."""

    request = snapshot.project()
    chars = len(request.system_prompt)
    chars += sum(_message_chars(message) for message in request.messages)
    for tool in request.tools:
        chars += len(tool.name) + len(tool.description)
        chars += len(json.dumps(dict(tool.input_schema), default=str))
    return _chars_to_tokens(chars)


def _clip(text: str, limit: int) -> str:
    """Return `text` within `limit` characters, keeping its head and tail."""

    if len(text) <= limit:
        return text
    marker = " … "
    keep = max(limit - len(marker), 0)
    head = keep * 2 // 3
    return text[:head] + marker + text[len(text) - (keep - head) :]


def _tool_summary_content(summary: str) -> str:
    """Return the replacement content for one tool result, within the cap."""

    body = " ".join(summary.split())
    return TOOL_SUMMARY_PREFIX + _clip(body, TOOL_SUMMARY_MAX_CHARS - len(TOOL_SUMMARY_PREFIX))


# -- Applying a compaction ---------------------------------------------------------


def compaction_start(node: CompactionNode | None, messages: Sequence[CanonicalMessage]) -> int:
    """Return the index of the first message the compaction keeps."""

    if node is None or node.through_info_id is None:
        return 0
    for index, message in enumerate(messages):
        if message.sys.info_id == node.through_info_id:
            return index + 1
    # The covered message is not in this list (a different view of the transcript):
    # keep everything rather than guess where the summary ends.
    return 0


def apply_compaction(
    node: CompactionNode | None,
    messages: Sequence[CanonicalMessage],
) -> list[CanonicalMessage]:
    """Return the compacted message list: summarized messages dropped, tool results shortened."""

    if node is None:
        return list(messages)
    kept = messages[compaction_start(node, messages) :]
    compacted: list[CanonicalMessage] = []
    for message in kept:
        summary = node.tool_summaries.get(message.sys.info_id)
        if summary is not None and message.kind == "tool_result":
            message = replace(message, content=summary)
        compacted.append(message)
    return compacted


def compaction_summary_part(
    node: CompactionNode | None,
    messages: Sequence[CanonicalMessage],
    graph: ContextGraph | None,
) -> PromptPart | None:
    """Render the compaction summary as a graph part, with still-running work.

    Live jobs and subagents started in the summarized stretch are listed from the
    graph, never from the summary text, so the agent keeps seeing work that is still
    running even after the message that started it is gone.
    """

    if node is None or not node.summary.strip():
        return None
    start = compaction_start(node, messages)
    if start == 0:
        return None
    dropped: set[str] = set()
    for message in messages[:start]:
        dropped.add(message.sys.info_id)
        dropped.update(call.sys.info_id for call in message.tool_calls)
    live: list[str] = []
    for graph_node in (graph.nodes.values() if graph is not None else ()):
        if graph_node.anchor not in dropped:
            continue
        if isinstance(graph_node, JobNode) and graph_node.status == "running":
            live.append(f"- shell job {graph_node.node_id} is still running: {graph_node.command}")
        elif isinstance(graph_node, SubagentNode) and graph_node.status == "running":
            live.append(
                f"- subagent {graph_node.node_id} is still running: {graph_node.title}"
            )
    content = (
        "CONVERSATION SUMMARY (the earlier part of this conversation was compacted; "
        "this summary replaces it):\n" + node.summary.strip()
    )
    if live:
        content += "\n\nSTILL RUNNING (started in the summarized part):\n" + "\n".join(live)
    return PromptPart(
        kind=SUMMARY_PART_KIND,
        source=f"graph:{COMPACTION_NODE_ID}",
        content=content,
        section="graph",
    )


# -- Compacting ----------------------------------------------------------------------


@dataclass(slots=True)
class CompactionRequest:
    """Everything one compaction needs from the agent loop.

    `messages` is the conversation before compaction (the transcript view the
    lens receives), `boundary_info_id` the current turn's first message, and
    `build` rebuilds the snapshot with a candidate compaction node applied.
    """

    key: tuple[str, str]
    messages: Sequence[CanonicalMessage]
    boundary_info_id: str | None
    current: CompactionNode | None
    limit: int
    build: Callable[[CompactionNode | None], ContextSnapshot]
    summarize: Summarizer
    at: str


@dataclass(slots=True)
class CompactionResult:
    """The compacted snapshot, the node to persist, and the steps that ran."""

    snapshot: ContextSnapshot
    node: CompactionNode
    steps: list[str] = field(default_factory=list)
    estimate_before: int = 0
    estimate_after: int = 0


class ContextCompactor:
    """Keep each inference's context within the configured size limit."""

    def __init__(self, settings: ContextLimitSettings | None = None) -> None:
        self._settings = settings or ContextLimitSettings()
        self._calibration: dict[tuple[str, str], float] = {}

    @property
    def settings(self) -> ContextLimitSettings:
        return self._settings

    # -- Measuring ---------------------------------------------------------------------

    def limit_for(self, context_window: int | None) -> int | None:
        return self._settings.limit_for(context_window)

    def calibration(self, key: tuple[str, str]) -> float:
        """Return the agent's provider-to-estimate ratio (1.0 before any call)."""

        return self._calibration.get(key, 1.0)

    def estimate(self, snapshot: ContextSnapshot, key: tuple[str, str]) -> int:
        """Estimate the snapshot's size in the provider's tokens."""

        return int(estimate_snapshot_tokens(snapshot) * self.calibration(key))

    def observe(self, snapshot: ContextSnapshot, key: tuple[str, str], input_tokens: int) -> None:
        """Calibrate the agent's estimate by the prompt size the provider reported."""

        raw = estimate_snapshot_tokens(snapshot)
        if raw <= 0 or input_tokens <= 0:
            return
        ratio = input_tokens / raw
        self._calibration[key] = min(max(ratio, _MIN_CALIBRATION), _MAX_CALIBRATION)

    def over_limit(
        self,
        snapshot: ContextSnapshot,
        *,
        context_window: int | None,
        key: tuple[str, str],
    ) -> int | None:
        """Return the limit when the snapshot exceeds it, else None."""

        limit = self.limit_for(context_window)
        if limit is None or self.estimate(snapshot, key) <= limit:
            return None
        return limit

    # -- Compacting --------------------------------------------------------------------

    def compact(self, request: CompactionRequest) -> CompactionResult:
        """Compact the context to the target; raise only when it cannot fit the limit."""

        key = request.key
        messages = list(request.messages)
        target = self._settings.target_for(request.limit)
        node = (
            replace(request.current, tool_summaries=dict(request.current.tool_summaries))
            if request.current is not None
            else CompactionNode(
                node_id=COMPACTION_NODE_ID,
                title="Context compaction",
                abstract="",
                status="active",
                created_at=request.at,
                updated_at=request.at,
                container_id=PROMPT_NODE_ID,
            )
        )
        snapshot = request.build(node)
        result = CompactionResult(
            snapshot=snapshot,
            node=node,
            estimate_before=self.estimate(request.build(request.current), key),
        )

        def fits(bound: int) -> bool:
            result.estimate_after = self.estimate(result.snapshot, key)
            return result.estimate_after <= bound

        positions = {message.sys.info_id: index for index, message in enumerate(messages)}
        horizon = positions.get(request.boundary_info_id or "", len(messages))

        def shorten(indices: list[int], step: str) -> bool:
            for batch in self._tool_batches(messages, indices, request.limit):
                result.node.tool_summaries.update(
                    self._summarize_tool_results(messages, batch, request.summarize)
                )
                result.snapshot = request.build(result.node)
                if step not in result.steps:
                    result.steps.append(step)
                if fits(target):
                    return True
            return fits(target)

        # Step 1: old tool results, oldest first.
        start = compaction_start(result.node, messages)
        if shorten(self._long_tool_results(messages, start, horizon, result.node), "tool_results"):
            return self._finish(result, request.at)

        # Step 2: the oldest stretch before the current turn becomes the summary.
        # The cut is chosen from per-message estimates, which overcount messages
        # the lens already folds, so a cut that falls short is followed by another.
        for _ in range(_MAX_SUMMARY_PASSES):
            start = compaction_start(result.node, messages)
            cut = self._choose_cut(messages, start, horizon, result, target, key)
            if cut is None:
                break
            result.node.summary = self._summarize_range(
                result.node.summary,
                messages[start:cut],
                result.node,
                request.summarize,
                request.limit,
                summary_chars=self._summary_chars(target),
            )
            result.node.through_info_id = messages[cut - 1].sys.info_id
            # Shortened results inside the summarized stretch are no longer shown.
            for message in messages[start:cut]:
                result.node.tool_summaries.pop(message.sys.info_id, None)
            result.snapshot = request.build(result.node)
            if "summary" not in result.steps:
                result.steps.append("summary")
            if fits(target):
                return self._finish(result, request.at)

        # Step 3: the current turn's tool results, all but the latest batch.
        last_agent = max(
            (index for index in range(horizon, len(messages)) if messages[index].role == "agent"),
            default=horizon,
        )
        if shorten(
            self._long_tool_results(messages, horizon, last_agent, result.node),
            "current_turn_tool_results",
        ):
            return self._finish(result, request.at)
        if fits(request.limit):
            return self._finish(result, request.at)
        raise ContextLimitExceeded(
            f"The context is about {result.estimate_after} tokens after compaction, "
            f"over the {request.limit}-token limit. The system prompt, tool definitions, "
            "and the current turn's latest messages alone do not fit."
        )

    def _finish(self, result: CompactionResult, at: str) -> CompactionResult:
        result.node.compactions += 1
        result.node.updated_at = at
        result.node.abstract = (
            f"{result.node.compactions} compaction(s); "
            f"{len(result.node.tool_summaries)} shortened tool result(s)"
        )
        return result

    @staticmethod
    def _summary_chars(target: int) -> int:
        """Return the summary's size budget: a quarter of the target, bounded."""

        return min(max(target * CHARS_PER_TOKEN // 4, _SUMMARY_MIN_CHARS), _SUMMARY_MAX_CHARS)

    # -- Step 1 and 3: tool results ----------------------------------------------------

    @staticmethod
    def _long_tool_results(
        messages: Sequence[CanonicalMessage],
        start: int,
        end: int,
        node: CompactionNode,
    ) -> list[int]:
        return [
            index
            for index in range(start, end)
            if messages[index].kind == "tool_result"
            and messages[index].sys.info_id not in node.tool_summaries
            and len(messages[index].content) > TOOL_SUMMARY_MAX_CHARS
        ]

    @staticmethod
    def _tool_batches(
        messages: Sequence[CanonicalMessage],
        indices: list[int],
        limit: int,
    ) -> list[list[int]]:
        """Group tool results into summarizer calls of a bounded input size."""

        budget = max(limit * CHARS_PER_TOKEN // 2, _TOOL_RESULT_INPUT_CHARS * 2)
        batches: list[list[int]] = []
        current: list[int] = []
        size = 0
        for index in indices:
            cost = min(len(messages[index].content), _TOOL_RESULT_INPUT_CHARS) + 200
            if current and size + cost > budget:
                batches.append(current)
                current, size = [], 0
            current.append(index)
            size += cost
        if current:
            batches.append(current)
        return batches

    @staticmethod
    def _summarize_tool_results(
        messages: Sequence[CanonicalMessage],
        batch: list[int],
        summarize: Summarizer,
    ) -> dict[str, str]:
        """Return replacement content for each tool result in one batch."""

        calls = {
            call.sys.info_id: call for message in messages for call in message.tool_calls
        }
        entries = []
        for index in batch:
            message = messages[index]
            call = calls.get(message.sys.parent_id or "")
            entries.append(
                {
                    "id": message.sys.info_id,
                    "tool": message.name or (call.name if call is not None else "tool"),
                    "call": dict(call.arguments) if call is not None else {},
                    "result": _clip(message.content, _TOOL_RESULT_INPUT_CHARS),
                }
            )
        summaries: dict[str, str] = {}
        raw = summarize(TOOL_RESULTS_PROMPT, json.dumps(entries, ensure_ascii=False, default=str))
        payload = extract_json_object(raw or "") if raw else None
        items = payload.get("summaries") if isinstance(payload, dict) else None
        for item in items if isinstance(items, list) else ():
            if not isinstance(item, dict):
                continue
            item_id, text = item.get("id"), item.get("summary")
            if isinstance(item_id, str) and isinstance(text, str) and text.strip():
                summaries[item_id] = _tool_summary_content(text)
        # A result the model skipped, or a failed call, falls back to its head and tail.
        for index in batch:
            message = messages[index]
            summaries.setdefault(message.sys.info_id, _tool_summary_content(message.content))
        return summaries

    # -- Step 2: the conversation summary ----------------------------------------------

    def _choose_cut(
        self,
        messages: Sequence[CanonicalMessage],
        start: int,
        horizon: int,
        result: CompactionResult,
        target: int,
        key: tuple[str, str],
    ) -> int | None:
        """Return the earliest safe cut that fits the target, else the latest safe cut.

        A cut at index `i` summarizes `messages[start:i]` and keeps `messages[i:]`.
        It must land on a user message (never a tool result) with every earlier tool
        call answered before it, and must keep at least one message.
        """

        ratio = self.calibration(key)
        current = result.estimate_after or self.estimate(result.snapshot, key)
        reserve = _chars_to_tokens(self._summary_chars(target))
        removed = 0
        open_calls: set[str] = set()
        chosen: int | None = None
        for index in range(start, min(horizon, len(messages) - 1) + 1):
            if index > start:
                message = messages[index - 1]
                removed += int(_chars_to_tokens(self._shown_chars(message, result.node)) * ratio)
                open_calls.update(call.sys.info_id for call in message.tool_calls)
                if message.kind == "tool_result":
                    open_calls.discard(message.sys.parent_id or "")
            if index == start or index >= len(messages):
                continue
            candidate = messages[index]
            if candidate.role != "user" or candidate.kind == "tool_result" or open_calls:
                continue
            chosen = index
            if current - removed + reserve <= target:
                break
        return chosen

    @staticmethod
    def _shown_chars(message: CanonicalMessage, node: CompactionNode) -> int:
        summary = node.tool_summaries.get(message.sys.info_id)
        if summary is not None and message.kind == "tool_result":
            return len(summary)
        return _message_chars(message)

    def _summarize_range(
        self,
        previous: str,
        stretch: Sequence[CanonicalMessage],
        node: CompactionNode,
        summarize: Summarizer,
        limit: int,
        *,
        summary_chars: int,
    ) -> str:
        """Fold `stretch` into the running summary, one bounded chunk at a time."""

        lines = [self._render_message(message, node) for message in stretch]
        chunk_budget = max(limit * CHARS_PER_TOKEN // 2, _MESSAGE_INPUT_CHARS * 2)
        chunks: list[list[str]] = []
        current: list[str] = []
        size = 0
        for line in lines:
            if current and size + len(line) > chunk_budget:
                chunks.append(current)
                current, size = [], 0
            current.append(line)
            size += len(line)
        if current:
            chunks.append(current)
        words = max(summary_chars // 6, 200)
        summary = previous
        for chunk in chunks:
            prompt = (
                f"Word limit: {words} words.\n\n"
                f"PREVIOUS SUMMARY:\n{summary.strip() or '(none)'}\n\n"
                "NEW MESSAGES:\n" + "\n".join(chunk)
            )
            text = summarize(SUMMARY_PROMPT, prompt)
            if text is not None and text.strip():
                summary = text.strip()
            else:
                summary = self._digest(summary, chunk)
            summary = _clip(summary, summary_chars)
        return summary

    @staticmethod
    def _render_message(message: CanonicalMessage, node: CompactionNode) -> str:
        """Render one message as a summarizer input line."""

        content = node.tool_summaries.get(message.sys.info_id, message.content)
        if message.kind == "tool_result":
            label = f"[tool result: {message.name or 'tool'}]"
        elif message.role == "agent":
            label = "[agent]"
        elif message.origin in {"user", ""}:
            label = "[user]"
        else:
            label = f"[{message.origin}]"
        line = f"{label} {_clip(content.strip(), _MESSAGE_INPUT_CHARS)}"
        for call in message.tool_calls:
            arguments = json.dumps(dict(call.arguments), ensure_ascii=False, default=str)
            line += f"\n  calls {call.name}({_clip(arguments, _DIGEST_LINE_CHARS)})"
        return line

    @staticmethod
    def _digest(previous: str, chunk: list[str]) -> str:
        """Return a mechanical summary when the summarizer call fails."""

        lines = [_clip(" ".join(line.split()), _DIGEST_LINE_CHARS) for line in chunk]
        body = "\n".join(lines)
        if previous.strip():
            return f"{previous.strip()}\n\nLATER MESSAGES (digest):\n{body}"
        return f"MESSAGES (digest; the summarizer was unavailable):\n{body}"
