"""Enforce the context size limit before every inference.

A context under the limit is sent exactly as the lens built it. Over the limit the
only remedy is compaction; the lens never folds by size. Compaction itself is not
implemented yet (see `docs/todos.md`), so an over-limit context raises
`NotImplementedError` instead of reaching the provider.

Sizes are estimated at four characters per token over the projected request
(system prompt, messages with their tool calls, and tool definitions), because
no tokenizer is available provider-neutrally.
"""

from __future__ import annotations

import json

from aiix.config.context_settings import ContextLimitSettings
from aiix.domain.context_snapshot import ContextSnapshot

CHARS_PER_TOKEN = 4


def estimate_snapshot_tokens(snapshot: ContextSnapshot) -> int:
    """Estimate the projected request's size in tokens."""

    request = snapshot.project()
    chars = len(request.system_prompt)
    for message in request.messages:
        chars += len(message.content)
        for call in message.tool_calls:
            chars += len(call.name) + len(json.dumps(dict(call.arguments), default=str))
    for tool in request.tools:
        chars += len(tool.name) + len(tool.description)
        chars += len(json.dumps(dict(tool.input_schema), default=str))
    return -(-chars // CHARS_PER_TOKEN)


class ContextCompactor:
    """Keep each inference's context within the configured size limit."""

    def __init__(self, settings: ContextLimitSettings | None = None) -> None:
        self._settings = settings or ContextLimitSettings()

    @property
    def settings(self) -> ContextLimitSettings:
        return self._settings

    def enforce(self, snapshot: ContextSnapshot, *, context_window: int | None) -> ContextSnapshot:
        """Return `snapshot` unchanged when it fits, else its compacted form."""

        limit = self._settings.limit_for(context_window)
        if limit is None:
            return snapshot
        estimate = estimate_snapshot_tokens(snapshot)
        if estimate <= limit:
            return snapshot
        return self.compact(snapshot, limit=limit, estimate=estimate)

    def compact(self, snapshot: ContextSnapshot, *, limit: int, estimate: int) -> ContextSnapshot:
        """Shrink an over-limit context to fit `limit`. Not implemented yet."""

        raise NotImplementedError(
            f"Context compaction is not implemented: the context is about {estimate} "
            f"tokens, over the {limit}-token limit."
        )
