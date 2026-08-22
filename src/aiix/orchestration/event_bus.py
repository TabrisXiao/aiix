"""The inbound package queues the orchestration layer is driven by.

`EventBus` carries addressed `PortPackage` workflow requests **into** the
Orchestrator, on two priority planes:

- **input plane** — normal inbound requests: frontend user turns *and* the runtime's
  `request.tool.exec`. FIFO.
- **emergency plane** — highest-priority inbound control (`request.run.stop`).
  `read_next` drains emergency **before** input on every tick, so a stop always
  preempts a queued message.

There is no outbound plane. Replies are addressed to an interface port and land in
that frontend's own inbox (`aiix_interface.InterfaceInbox`), which is what makes
ordering a per-port property and lets several frontends attach without sharing one
queue. `Orchestrator._publish` is the only writer of outbound traffic, and the
recorder's outbound tap lives there for the same reason.

Packages ride the bus in the same envelope the addressed port admitted; there is no
translation to a second event envelope in process.

`queue.Queue` is thread-safe, so no extra locking is needed here.
"""

from __future__ import annotations

import queue
from typing import Any

from aiix.orchestration.ports import PortPackage
from aiix.unit import AiixUnit

# Sentinel placed on the input queue to signal end-of-input to the dispatch loop.
_INPUT_EOF = object()

# How long `read_next` sleeps between emergency re-checks while blocking on input,
# so an emergency package enqueued during the wait is still picked up promptly.
_EMERGENCY_POLL_INTERVAL = 0.05


class EventBus(AiixUnit):
    """Own the inbound input and emergency package queues."""

    def __init__(self) -> None:
        """Create empty input and emergency queues."""

        super().__init__()
        self._input: queue.Queue[Any]
        self._emergency: queue.Queue[PortPackage]
        self._recorder: Any = None
        self.start()

    def set_recorder(self, recorder: Any) -> None:
        """Attach a passive observer of the inbound traffic crossing the bus.

        The recorder is never consulted about delivery — it only watches. Outbound
        traffic is tapped in `Orchestrator._publish`, which is the only place it
        passes now that each frontend receives on its own inbox.
        """

        self._recorder = recorder

    def _observe(self, direction: str, package: Any) -> None:
        """Offer one package to the recorder without ever affecting delivery."""

        recorder = self._recorder
        if recorder is None or not isinstance(package, PortPackage):
            return
        recorder.record(direction, package)

    def _on_start(self) -> None:
        """Create fresh communication planes."""

        self._input = queue.Queue()
        self._emergency = queue.Queue()

    def _on_stop(self) -> None:
        """Wake and end the input consumer."""

        self.close_input()

    # -- Inbound: a producer emits, the orchestrator consumes -------------------

    def put_input(self, package: PortPackage) -> None:
        """Push one normal inbound request onto the input plane."""

        self._observe("in", package)
        self._input.put(package)

    def put_emergency(self, package: PortPackage) -> None:
        """Push one high-priority inbound control package (interrupt / kill)."""

        self._observe("in", package)
        self._emergency.put(package)

    def submit(self, package: PortPackage) -> None:
        """Route one inbound package to the plane its data type calls for.

        Observed like `put_input` and `put_emergency`. It was not, and that made a
        record's direction depend on which method a caller happened to use rather than
        on what the traffic was: a package arriving by port lands here, one arriving
        directly lands there, and only the second was recorded. Every inbound package now
        produces an `in` record whichever route it took, and a port-routed one produces
        a `port` record as well — the hop that carried it, naming both ends. That is the
        same pairing outbound has, where `out` says what was said and `port` says who it
        was handed to.
        """

        self._observe("in", package)
        if bool(getattr(package.data_type, "is_emergency", False)):
            self._emergency.put(package)
        else:
            self._input.put(package)

    def close_input(self) -> None:
        """Signal end-of-input so the orchestrator dispatch loop can exit."""

        self._input.put(_INPUT_EOF)

    def read_next(self, timeout: float | None = None) -> PortPackage | None:
        """Return the next inbound package, emergency first, or None at EOF.

        The emergency plane is drained ahead of the input plane on every call, so a
        `request.run.stop` always preempts queued normal input. While blocking on
        input, emergency is re-checked on a short tick so a stop that arrives during
        the wait is still handled before the next queued package. Raises `queue.Empty`
        when `timeout` expires without a package.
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

    # Outbound traffic does not pass through here. Every reply is addressed to an
    # interface port and delivered into that frontend's own inbox, so there is no
    # outbound queue to push to and nothing for a second consumer to race for.
