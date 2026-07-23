"""Queue-based I/O conduit between the protocol and a frontend.

`InterfaceProtocol` does not print or read the terminal directly. Instead it goes
through one `InterfaceIO`:

- **Output**: everything the protocol produces — `handle_input` results, backend
  events, tool stream chunks, outgoing requests, and lifecycle notices — is pushed
  onto an output queue as an `IOMessage`. A frontend drains that queue and renders
  each item however it likes (plain text, widgets, JSON).
- **Input**: user input is pushed onto an input queue; the protocol reads from it.

Because there is a single output queue with a single draining consumer, output no
longer races between the reader thread and the main thread — the whole point that
motivated this object. `queue.Queue` is already thread-safe, so no extra locking is
needed here.
"""

from __future__ import annotations

import queue
from dataclasses import dataclass, field
from typing import Any

# Sentinel placed on the input queue to signal end-of-input.
_INPUT_EOF = object()


@dataclass
class IOMessage:
    """One structured item on the output queue.

    `kind` tells a frontend how to render `payload`:
    - `request`  — an outgoing protocol request (a raw envelope dict)
    - `event`    — an incoming backend control message (a raw protocol dict)
    - `stream`   — a tool stdout/stderr chunk: `{"headers": {...}, "content": "..."}`
    - `response` — an `InterfaceResponse.to_dict()` from `handle_input`
    - `system`   — frontend chrome text: `{"text": "..."}`
    - `closed`   — the backend stream closed unexpectedly
    """

    kind: str
    payload: dict[str, Any] = field(default_factory=dict)


class InterfaceIO:
    """Own the output and input queues the protocol and a frontend share."""

    def __init__(self) -> None:
        """Create empty output and input queues."""

        self._output: queue.Queue[IOMessage] = queue.Queue()
        self._input: queue.Queue[Any] = queue.Queue()

    # -- Output: the protocol emits, a frontend consumes ------------------------

    def emit(self, kind: str, payload: dict[str, Any] | None = None) -> None:
        """Push one output item onto the output queue."""

        self._output.put(IOMessage(kind=kind, payload=payload or {}))

    def emit_request(self, request: dict[str, Any]) -> None:
        """Push one outgoing request envelope."""

        self.emit("request", request)

    def emit_event(self, message: dict[str, Any]) -> None:
        """Push one incoming backend control message."""

        self.emit("event", message)

    def emit_stream(self, headers: dict[str, str], content: str) -> None:
        """Push one tool stdout/stderr stream chunk."""

        self.emit("stream", {"headers": dict(headers), "content": content})

    def emit_response(self, response: dict[str, Any]) -> None:
        """Push one `handle_input` result (already `to_dict()`-ed)."""

        self.emit("response", response)

    def emit_system(self, text: str) -> None:
        """Push one frontend chrome line."""

        self.emit("system", {"text": text})

    def emit_closed(self) -> None:
        """Push the backend-closed notice."""

        self.emit("closed", {})

    def poll_output(self, block: bool = True, timeout: float | None = None) -> IOMessage | None:
        """Return the next output item, or None on timeout/empty."""

        try:
            return self._output.get(block=block, timeout=timeout)
        except queue.Empty:
            return None

    def drain_output(self) -> list[IOMessage]:
        """Return all currently queued output items without blocking."""

        items: list[IOMessage] = []
        while True:
            try:
                items.append(self._output.get_nowait())
            except queue.Empty:
                return items

    # -- Input: a frontend produces, the protocol consumes ----------------------

    def put_input(self, text: str) -> None:
        """Push one user input line for the protocol to read."""

        self._input.put(text)

    def close_input(self) -> None:
        """Signal end-of-input to the protocol."""

        self._input.put(_INPUT_EOF)

    def read_input(self, timeout: float | None = None) -> str | None:
        """Return the next input line, or None at end-of-input.

        Blocks until a line is available. With `timeout` set, it raises
        `queue.Empty` when the wait expires — so a consumer loop can poll (and stay
        responsive to Ctrl+C) while still telling a timeout apart from real EOF.
        """

        item = self._input.get(timeout=timeout)
        return None if item is _INPUT_EOF else item
