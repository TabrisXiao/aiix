"""The event bus every part of the orchestration layer communicates through.

`EventBus` is the single seam the orchestration layer talks through — with its own
subsystems (the runtime, tool executors) and with the frontend. It carries typed
`Event` objects (see `event_contract`) in **both** directions:

- **input plane** — normal inbound requests: frontend user turns *and* the runtime's
  `request.tool.exec`. FIFO.
- **emergency plane** — highest-priority inbound control (`request.run.stop`).
  `read_next` drains emergency **before** input on every tick, so a stop always
  preempts a queued message.
- **output plane** — outbound signals, info, and stream chunks, pushed by the
  orchestrator and drained by the frontend's single renderer.

Events ride the bus as objects, never as dicts: there is no serialization hop
in-process. A wire bridge (for a separate-process UI) is the only thing that would
convert to/from JSON, at the boundary.

The output plane also carries `RenderNotice` items — frontend-local chrome that
never crossed the orchestration boundary (see
`docs/event-communication-contract.md` §3.1). They share the queue so the single
consumer keeps everything in order, but they are not part of the contract.

`queue.Queue` is thread-safe, so no extra locking is needed here.
"""

from __future__ import annotations

import queue
from dataclasses import dataclass
from typing import Any

from aiix.orchestration.event_contract import Event
from aiix.unit import AiixUnit

# Sentinel placed on the input queue to signal end-of-input to the dispatch loop.
_INPUT_EOF = object()

# How long `read_next` sleeps between emergency re-checks while blocking on input,
# so an emergency event enqueued during the wait is still picked up promptly.
_EMERGENCY_POLL_INTERVAL = 0.05


@dataclass(slots=True)
class RenderNotice:
    """One frontend-local render item on the output plane.

    Not part of the event contract — this is the frontend talking to its own
    renderer. `kind` tells it how to present `payload`:

    - `request`  — an outgoing `Event` the frontend chose to trace
    - `input`    — replayed input rendered like its live origin
    - `response` — an `InterfaceResponse.to_dict()` from `handle_input`
    - `system`   — chrome text
    - `closed`   — the orchestration loop closed unexpectedly
    """

    kind: str
    payload: Any = None


class EventBus(AiixUnit):
    """Own the inbound (input + emergency) and outbound (output) event queues."""

    def __init__(self) -> None:
        """Create empty input, emergency, and output queues."""

        super().__init__()
        self._input: queue.Queue[Any]
        self._emergency: queue.Queue[Event]
        self._output: queue.Queue[Any]
        self._recorder: Any = None
        self.start()

    def set_recorder(self, recorder: Any) -> None:
        """Attach a passive observer of everything crossing the bus.

        The recorder is never consulted about delivery — it only watches. Both
        directions pass through here, which is why the tap belongs on the bus rather
        than on the outbound plane alone.
        """

        self._recorder = recorder

    def _observe(self, direction: str, event: Any) -> None:
        """Offer one event to the recorder without ever affecting delivery."""

        recorder = self._recorder
        if recorder is None or not isinstance(event, Event):
            return
        recorder.record(direction, event)

    def _on_start(self) -> None:
        """Create fresh communication planes."""

        self._input = queue.Queue()
        self._emergency = queue.Queue()
        self._output = queue.Queue()

    def _on_stop(self) -> None:
        """Wake and end the input consumer."""

        self.close_input()

    # -- Inbound: a producer emits, the orchestrator consumes -------------------

    def put_input(self, event: Event) -> None:
        """Push one normal inbound request onto the input plane."""

        self._observe("in", event)
        self._input.put(event)

    def put_emergency(self, event: Event) -> None:
        """Push one high-priority inbound control event (interrupt / kill)."""

        self._observe("in", event)
        self._emergency.put(event)

    def submit(self, event: Event) -> None:
        """Route one inbound event to the plane its type calls for."""

        if event.type.is_emergency:
            self._emergency.put(event)
        else:
            self._input.put(event)

    def close_input(self) -> None:
        """Signal end-of-input so the orchestrator dispatch loop can exit."""

        self._input.put(_INPUT_EOF)

    def read_next(self, timeout: float | None = None) -> Event | None:
        """Return the next inbound event, emergency first, or None at EOF.

        The emergency plane is drained ahead of the input plane on every call, so a
        `request.run.stop` always preempts queued normal input. While blocking on
        input, emergency is re-checked on a short tick so a stop that arrives during
        the wait is still handled before the next queued event. Raises `queue.Empty`
        when `timeout` expires without any event.
        """

        try:
            return self._emergency.get_nowait()
        except queue.Empty:
            pass

        deadline = None if timeout is None else timeout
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

    def emit(self, event: Event) -> None:
        """Push one outbound contract event onto the output plane."""

        self._observe("out", event)
        self._output.put(event)

    def emit_notice(self, kind: str, payload: Any = None) -> None:
        """Push one frontend-local render item onto the output plane."""

        self._output.put(RenderNotice(kind=kind, payload=payload))

    def emit_port_package(self, interface_id: str, package: dict[str, Any]) -> None:
        """Deliver one port package addressed to an attached frontend.

        The transitional carrier for D2/D3: the frontend is already a port target, but
        the output plane is still how bytes reach it. When the plane goes, only this
        method changes -- senders address the interface by id either way.
        """

        self.emit_notice("port", {"interface_id": interface_id, "package": package})

    def emit_request_trace(self, event: Event) -> None:
        """Push an outgoing request for a frontend trace/inspector view."""

        self.emit_notice("request", event)

    def emit_response(self, response: dict[str, Any]) -> None:
        """Push one frontend-side `InterfaceResponse` result (already `to_dict()`)."""

        self.emit_notice("response", response)

    def emit_system(self, text: str) -> None:
        """Push one frontend chrome line."""

        self.emit_notice("system", text)

    def emit_closed(self) -> None:
        """Push the orchestration-closed notice."""

        self.emit_notice("closed")

    def poll_output(self, block: bool = True, timeout: float | None = None):
        """Return the next output item (`Event` or `RenderNotice`), or None."""

        try:
            return self._output.get(block=block, timeout=timeout)
        except queue.Empty:
            return None

    def drain_output(self) -> list[Any]:
        """Return all currently queued output items without blocking."""

        items: list[Any] = []
        while True:
            try:
                items.append(self._output.get_nowait())
            except queue.Empty:
                return items
