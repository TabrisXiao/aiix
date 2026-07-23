"""The gateway conduit between the orchestration layer and a frontend.

`InterfaceIO` is the single seam the orchestration layer talks through. It carries
the gateway contract in **both** directions:

- **input plane** — normal inbound gateway requests: frontend user turns *and*
  runtime→orchestration tool-exec requests. FIFO, `put_input` / drained by
  `read_next`.
- **emergency plane** — highest-priority inbound control (interrupt a run, kill a
  running shell). `read_next` drains emergency **before** input on every tick, so a
  stop always preempts a queued message.
- **output plane** — outbound gateway messages (signals, events, stream frames),
  pushed by the orchestrator and drained by the frontend renderer.

Every inbound message is a contract envelope dict with a `source` signature naming
its producer (`frontend`, `agent_runtime`). Because there is a single output queue
with a single draining consumer, outbound rendering never races between the
dispatch thread and run/tool workers. `queue.Queue` is thread-safe, so no extra
locking is needed here.
"""

from __future__ import annotations

import queue
from dataclasses import dataclass, field
from typing import Any

# Sentinel placed on the input queue to signal end-of-input to the dispatch loop.
_INPUT_EOF = object()

# How long `read_next` sleeps between emergency re-checks while blocking on input,
# so an emergency message enqueued during the wait is still picked up promptly.
_EMERGENCY_POLL_INTERVAL = 0.05


@dataclass
class IOMessage:
    """One structured item on the output queue.

    `kind` tells a frontend how to render `payload`:
    - `request`  — an outgoing gateway request the frontend chose to trace
    - `event`    — a control message from the orchestrator (a raw protocol dict)
    - `stream`   — a tool stdout/stderr chunk: `{"headers": {...}, "content": "..."}`
    - `response` — an `InterfaceResponse.to_dict()` produced frontend-side
    - `system`   — frontend chrome text: `{"text": "..."}`
    - `closed`   — the orchestration loop closed unexpectedly
    """

    kind: str
    payload: dict[str, Any] = field(default_factory=dict)


class InterfaceIO:
    """Own the inbound (input + emergency) and outbound (output) gateway queues."""

    def __init__(self) -> None:
        """Create empty input, emergency, and output queues."""

        self._input: queue.Queue[Any] = queue.Queue()
        self._emergency: queue.Queue[Any] = queue.Queue()
        self._output: queue.Queue[IOMessage] = queue.Queue()

    # -- Inbound: a producer emits, the orchestrator consumes -------------------

    def put_input(self, message: dict[str, Any]) -> None:
        """Push one normal inbound gateway request (a contract envelope dict)."""

        self._input.put(message)

    def put_emergency(self, message: dict[str, Any]) -> None:
        """Push one high-priority inbound control request (interrupt / kill)."""

        self._emergency.put(message)

    def close_input(self) -> None:
        """Signal end-of-input so the orchestrator dispatch loop can exit."""

        self._input.put(_INPUT_EOF)

    def read_next(self, timeout: float | None = None) -> dict[str, Any] | None:
        """Return the next inbound request, emergency first, or None at EOF.

        The emergency plane is drained ahead of the input plane on every call, so a
        `request.run.stop` always preempts queued normal input. While blocking on
        input, emergency is re-checked on a short tick so a stop that arrives during
        the wait is still handled before the next queued message. Raises
        `queue.Empty` when `timeout` expires without any message.
        """

        try:
            return self._emergency.get_nowait()
        except queue.Empty:
            pass

        deadline = None if timeout is None else (timeout)
        waited = 0.0
        while True:
            try:
                return self._emergency.get_nowait()
            except queue.Empty:
                pass

            wait_slice = _EMERGENCY_POLL_INTERVAL
            if deadline is not None:
                remaining = deadline - waited
                if remaining <= 0:
                    raise queue.Empty()
                wait_slice = min(wait_slice, remaining)

            try:
                item = self._input.get(timeout=wait_slice)
            except queue.Empty:
                waited += wait_slice
                continue
            return None if item is _INPUT_EOF else item

    # -- Outbound: the orchestrator emits, a frontend consumes ------------------

    def emit(self, kind: str, payload: dict[str, Any] | None = None) -> None:
        """Push one output item onto the output queue."""

        self._output.put(IOMessage(kind=kind, payload=payload or {}))

    def emit_request(self, request: dict[str, Any]) -> None:
        """Push one outgoing request envelope for a frontend trace/inspector."""

        self.emit("request", request)

    def emit_event(self, message: dict[str, Any]) -> None:
        """Push one control message (signal / event) from the orchestrator."""

        self.emit("event", message)

    # Kept as an alias for readers that think in terms of "control messages".
    emit_control = emit_event

    def emit_stream(self, headers: dict[str, str], content: str) -> None:
        """Push one tool stdout/stderr stream chunk."""

        self.emit("stream", {"headers": dict(headers), "content": content})

    def emit_response(self, response: dict[str, Any]) -> None:
        """Push one frontend-side `InterfaceResponse` result (already `to_dict()`)."""

        self.emit("response", response)

    def emit_system(self, text: str) -> None:
        """Push one frontend chrome line."""

        self.emit("system", {"text": text})

    def emit_closed(self) -> None:
        """Push the orchestration-closed notice."""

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
