"""The frontend's own receive queue: the far end of its port.

Where the Orchestrator holds an `InterfaceEndpoint` addressed by an interface id,
the frontend holds the `InterfaceInbox` that endpoint delivers into. One queue per
attached frontend, which is what makes ordering **per port** an explicit property
rather than something inherited from a single shared consumer (D3).

Two kinds of item come out of it:

- contract `Event` objects, unwrapped here from the `event` packages the
  Orchestrator sends, so nothing downstream of the inbox has to know about the
  package envelope;
- `RenderNotice` chrome the frontend put there itself.

`RenderNotice` lives here rather than on the bus because it never crossed the
orchestration boundary — it is the frontend talking to its own renderer. It shares
the inbox queue so a single consumer keeps chrome ordered against real events, but
it is not part of the contract and no longer travels anywhere the backend can see.
"""

from __future__ import annotations

import queue
from dataclasses import dataclass
from typing import Any

from aiix.orchestration.event_contract import Event
from aiix.orchestration.ports import read_package


@dataclass(slots=True)
class RenderNotice:
    """One frontend-local render item.

    Not part of the event contract. `kind` tells the renderer how to present
    `payload`:

    - `request`  — an outgoing `Event` the frontend chose to trace
    - `input`    — replayed input rendered like its live origin
    - `response` — an `InterfaceResponse.to_dict()` from `handle_input`
    - `system`   — chrome text
    - `closed`   — the orchestration loop closed unexpectedly
    - `port`     — a package addressed to this frontend that was not an `event`
    """

    kind: str
    payload: Any = None


class InterfaceInbox:
    """Receive packages addressed to one frontend and hand them to its renderer.

    `deliver` is the callable handed to the Orchestrator at attach time. It matches
    what `InterfaceEndpoint` calls, so the Orchestrator's side of the port needs no
    idea what a frontend does with what it is given.

    `queue.Queue` is thread-safe: the Orchestrator's threads deliver, the frontend's
    single consumer drains, and no extra locking is needed.
    """

    __slots__ = ("_items",)

    def __init__(self) -> None:
        """Create an empty inbox."""

        self._items: queue.Queue[Any] = queue.Queue()

    # -- The port's far end -----------------------------------------------------

    def deliver(
        self,
        interface_id: str,
        package: dict[str, Any],
        source_id: str = "",
    ) -> None:
        """Accept one package addressed to this frontend.

        `source_id` names the verified sender. A frontend has no use for it today —
        everything it receives comes from the orchestrator — so it is carried and not
        read, rather than dropped at the boundary.

        An `event` package is unwrapped, because an `Event` is what every consumer
        downstream already reads. Anything else is surfaced as `port` chrome rather
        than dropped: a frontend that cannot parse a package should still be able to
        show that one arrived.
        """

        name, data = read_package(package)
        event = data.get("event")
        if name == "event" and isinstance(event, Event):
            self._items.put(event)
            return
        self._items.put(
            RenderNotice(
                kind="port",
                payload={
                    "interface_id": interface_id,
                    "from": source_id,
                    "package": package,
                },
            )
        )

    # -- Frontend-local chrome --------------------------------------------------

    def notice(self, kind: str, payload: Any = None) -> None:
        """Queue one frontend-local render item in order with real events."""

        self._items.put(RenderNotice(kind=kind, payload=payload))

    def note_request(self, request: Event) -> None:
        """Queue an outgoing request for a frontend trace/inspector view."""

        self.notice("request", request)

    def note_response(self, response: dict[str, Any]) -> None:
        """Queue one frontend-side `InterfaceResponse` result (already `to_dict()`)."""

        self.notice("response", response)

    def note_system(self, text: str) -> None:
        """Queue one frontend chrome line."""

        self.notice("system", text)

    def note_closed(self) -> None:
        """Queue the orchestration-closed notice."""

        self.notice("closed")

    # -- Draining ---------------------------------------------------------------

    def poll(self, block: bool = True, timeout: float | None = None) -> Any | None:
        """Return the next item (`Event` or `RenderNotice`), or None if none came."""

        try:
            return self._items.get(block=block, timeout=timeout)
        except queue.Empty:
            return None

    def drain(self) -> list[Any]:
        """Return every currently queued item without blocking."""

        items: list[Any] = []
        while True:
            try:
                items.append(self._items.get_nowait())
            except queue.Empty:
                return items
