"""Transient dependency planning for requests issued by a runtime."""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from enum import Enum
from typing import Any

from aiix.runtime.runtime_scheduler import RuntimeMailboxFullError


# Reached by a `close` report: the work ran and said how it turned out. Both release
# dependents, because "depends_on" means "that work is over", not "that work worked"
# (refactor.md D1 Q1). A dependent gets to see the failure instead of waiting behind it.
CLOSED_REQUEST_STATUSES = frozenset({"succeeded", "failed"})

# Every status a request stops at. `cancelled` is the one that is *not* a close: no
# report ever arrived and the work may never have run, so dependents are cancelled with
# it rather than released. These describe the *request*, not the runtime that served
# it — see refactor.md G4.
TERMINAL_REQUEST_STATUSES = CLOSED_REQUEST_STATUSES | frozenset({"cancelled"})


class RequestStage(Enum):
    """Whether a report leaves its request open or ends it.

    This is the one item that decides closure. Nothing in the transport tracks it: a
    port send only reports admission, and a runtime learns that work finished because
    the report says so.
    """

    # More is coming. The request stays open and its dependents stay blocked.
    UPDATE = "update"

    # The last report for this request. It closes, releasing anything waiting on it.
    CLOSE = "close"

    @classmethod
    def parse(cls, value: object) -> "RequestStage | None":
        """Return the stage for a wire value, or None if it is not one."""

        if not isinstance(value, str):
            return None
        try:
            return cls(value)
        except ValueError:
            return None


@dataclass(slots=True, frozen=True)
class RequestResponse:
    """One report about a request, from the runtime that took it on.

    Carries no runtime identifier. Both ends already hold the other's: the requester
    recorded who it dispatched to, and the reporter recorded who asked. A report only
    has to say *which* work it concerns.

    It names two signatures because work is identified by ``runtime_id`` +
    ``signature_id`` on each side:

    - ``signature_id`` — the requester's request, so it knows what this answers;
    - ``reporter_signature_id`` — the reporter's key for the work, so the requester can
      name that job when it later changes or cancels it.
    """

    signature_id: str
    stage: RequestStage
    reporter_signature_id: str = ""
    content: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.signature_id.strip():
            raise ValueError("A request response requires a signature_id.")
        if not isinstance(self.stage, RequestStage):
            raise ValueError("A request response requires a RequestStage.")

    @property
    def closes_request(self) -> bool:
        """Return whether this report ends its request."""

        return self.stage is RequestStage.CLOSE

    def to_dict(self) -> dict[str, Any]:
        """Convert to the wire shape carried inside a port package."""

        return {
            "signature_id": self.signature_id,
            "reporter_signature_id": self.reporter_signature_id,
            "stage": self.stage.value,
            "content": dict(self.content),
        }

    @classmethod
    def from_dict(cls, payload: object) -> "RequestResponse | None":
        """Build one report from wire data, or None if it is not a valid report."""

        if not isinstance(payload, dict):
            return None
        stage = RequestStage.parse(payload.get("stage"))
        signature_id = payload.get("signature_id")
        if stage is None or not isinstance(signature_id, str) or not signature_id:
            return None
        content = payload.get("content")
        return cls(
            signature_id=signature_id,
            stage=stage,
            reporter_signature_id=str(payload.get("reporter_signature_id") or ""),
            content=dict(content) if isinstance(content, dict) else {},
        )


@dataclass(slots=True)
class RuntimeRequest:
    """Track one signed child request without persisting its response.

    A request may receive several responses. ``latest_partial`` holds only the most
    recent non-final one: partials are delivered to the requester as they arrive and
    are never accumulated, because a long-lived subscription would otherwise grow
    without bound. ``response`` holds the single final response that closes it.
    """

    signature: str
    payload: Any
    depends_on: tuple[str, ...]
    status: str = "planned"
    response: Any = None
    latest_partial: Any = None
    # Who this was sent to. Held here so the requester can reach the same runtime again
    # to change or cancel the work — a report never has to carry a routing identifier.
    target_runtime_id: str = ""
    # The reporter's own key for the work. Together with `target_runtime_id` it
    # identifies the job inside that runtime, which is what a later instruction about
    # this request has to name.
    reporter_signature_id: str = ""


class RuntimeRequestController:
    """Plan dependencies and completion policy on the requesting-runtime side.

    The orchestrator only routes signed requests. This controller deliberately
    lives with the requesting runtime because only that runtime knows whether
    two requests are independent, ordered, or should be cancelled together.
    Responses are transient and are never copied into ``RuntimeRecord``.

    Lifecycle: ``planned`` -> ``dispatched`` -> ``accepted`` -> terminal.
    ``dispatched`` means handed to the orchestrator; ``accepted`` means the target
    confirmed receipt. They are distinct because ``dispatched`` -> rejected is a legal
    outcome. Acceptance never closes a request — only a final response does.
    """

    _TERMINAL = TERMINAL_REQUEST_STATUSES
    _CLOSED = CLOSED_REQUEST_STATUSES
    _OPEN_AFTER_DISPATCH = frozenset({"dispatched", "accepted"})

    def __init__(self, max_pending_requests: int = 64) -> None:
        """Create an empty, thread-safe request graph."""

        if max_pending_requests < 1:
            raise ValueError("max_pending_requests must be at least 1.")
        self._lock = threading.RLock()
        self._changed = threading.Condition(self._lock)
        self._requests: dict[str, RuntimeRequest] = {}
        self._used_signatures: set[str] = set()
        self._max_pending_requests = max_pending_requests

    def plan(
        self,
        signature: str,
        payload: Any,
        *,
        depends_on: tuple[str, ...] = (),
    ) -> RuntimeRequest:
        """Add a signed request whose dependencies have already been planned."""

        if not signature:
            raise ValueError("A runtime request signature is required.")
        with self._lock:
            if signature in self._used_signatures:
                raise ValueError(f"Duplicate runtime request signature: {signature}")
            if sum(
                request.status not in self._TERMINAL
                for request in self._requests.values()
            ) >= self._max_pending_requests:
                raise RuntimeMailboxFullError(
                    "request",
                    self._max_pending_requests,
                )
            missing = [item for item in depends_on if item not in self._requests]
            if missing:
                raise ValueError(
                    "Runtime request dependencies must be planned first: "
                    + ", ".join(missing)
                )
            request = RuntimeRequest(
                signature=signature,
                payload=payload,
                depends_on=tuple(depends_on),
            )
            self._requests[signature] = request
            self._used_signatures.add(signature)
            return request

    def plan_independent_group(
        self,
        items: tuple[tuple[str, Any], ...],
    ) -> tuple[RuntimeRequest, ...]:
        """Atomically add one independent group or reject it without partial state."""

        if not items:
            return ()
        signatures = tuple(signature for signature, _payload in items)
        if any(not signature for signature in signatures):
            raise ValueError("A runtime request signature is required.")
        if len(signatures) != len(set(signatures)):
            raise ValueError("A runtime request group contains duplicate signatures.")
        with self._lock:
            duplicate = next(
                (signature for signature in signatures if signature in self._used_signatures),
                None,
            )
            if duplicate is not None:
                raise ValueError(f"Duplicate runtime request signature: {duplicate}")
            pending = sum(
                request.status not in self._TERMINAL
                for request in self._requests.values()
            )
            if pending + len(items) > self._max_pending_requests:
                raise RuntimeMailboxFullError(
                    "request",
                    self._max_pending_requests,
                )
            requests = tuple(
                RuntimeRequest(
                    signature=signature,
                    payload=payload,
                    depends_on=(),
                )
                for signature, payload in items
            )
            for request in requests:
                self._requests[request.signature] = request
                self._used_signatures.add(request.signature)
            return requests

    def ready(self) -> tuple[RuntimeRequest, ...]:
        """Return planned requests whose dependencies have all closed.

        Closed, not succeeded: a failed dependency releases its dependents so they can
        read the failure from its response. A cancelled one does not — cancellation
        cascades instead, because no report ever described the work.
        """

        with self._lock:
            return tuple(
                request
                for request in self._requests.values()
                if request.status == "planned"
                and all(
                    self._requests[dependency].status in self._CLOSED
                    for dependency in request.depends_on
                )
            )

    def mark_dispatched(self, signature: str, target_runtime_id: str = "") -> None:
        """Mark one ready request as handed to the orchestrator.

        `target_runtime_id` is the runtime the request went to. Recording it here is
        what lets a report omit routing identifiers: the requester already knows who
        it is talking to.
        """

        with self._lock:
            request = self._require(signature)
            if request.status != "planned":
                raise RuntimeError(
                    f"Runtime request is not planned: {signature} ({request.status})"
                )
            if not all(
                self._requests[dependency].status in self._CLOSED
                for dependency in request.depends_on
            ):
                raise RuntimeError(f"Runtime request dependencies are not ready: {signature}")
            request.status = "dispatched"
            if target_runtime_id:
                request.target_runtime_id = target_runtime_id

    def mark_accepted(self, signature: str) -> None:
        """Record that the target confirmed receipt of a dispatched request.

        Acceptance is a handshake, not a response: the request stays open until a
        final response arrives. A busy target still accepts, which is safe precisely
        because acceptance promises nothing about completion.
        """

        with self._lock:
            request = self._require(signature)
            if request.status != "dispatched":
                raise RuntimeError(
                    f"Runtime request is not dispatched: {signature} ({request.status})"
                )
            request.status = "accepted"
            self._changed.notify_all()

    def respond(
        self,
        signature: str,
        value: Any,
        *,
        final: bool,
        success: bool = True,
        reporter_signature_id: str = "",
    ) -> None:
        """Record one response against an open request.

        A non-final response updates ``latest_partial`` and leaves the request open;
        `success` is ignored for it, because how the work turned out is not yet known.
        The final response closes the request and unblocks its dependents — whether it
        reports success or failure. `success` decides the closed status the dependents
        will read, not whether they run.

        `reporter_signature_id` is the reporter's key for the work. The first report
        usually carries it, and it is kept so a later instruction about this request can
        name the job inside the reporting runtime.
        """

        with self._lock:
            request = self._require(signature)
            if request.status not in {"planned", *self._OPEN_AFTER_DISPATCH}:
                raise RuntimeError(
                    f"Runtime request is already terminal: {signature} ({request.status})"
                )
            if reporter_signature_id:
                request.reporter_signature_id = reporter_signature_id
            if not final:
                request.latest_partial = value
                self._changed.notify_all()
                return
            request.response = value
            request.status = "succeeded" if success else "failed"
            # A failure is still a close. Dependents are released, not cancelled: the
            # requester planned them and is entitled to decide what a failed
            # prerequisite means. Only cancellation cascades.
            self._changed.notify_all()

    def cancel(self, signature: str) -> bool:
        """Cancel one non-terminal request and all requests that depend on it."""

        with self._lock:
            request = self._require(signature)
            if request.status in self._TERMINAL:
                return False
            request.status = "cancelled"
            self._cancel_dependents_locked(signature)
            self._changed.notify_all()
            return True

    def cancel_siblings(self, signature: str) -> tuple[str, ...]:
        """Cancel unfinished requests in the same transient request group."""

        with self._lock:
            self._require(signature)
            cancelled: list[str] = []
            for candidate in self._requests.values():
                if candidate.signature == signature or candidate.status in self._TERMINAL:
                    continue
                candidate.status = "cancelled"
                cancelled.append(candidate.signature)
            if cancelled:
                self._changed.notify_all()
            return tuple(cancelled)

    def cancel_all(self) -> tuple[str, ...]:
        """Cancel every unfinished request and wake response waiters."""

        with self._changed:
            cancelled: list[str] = []
            for request in self._requests.values():
                if request.status in self._TERMINAL:
                    continue
                request.status = "cancelled"
                cancelled.append(request.signature)
            if cancelled:
                self._changed.notify_all()
            return tuple(cancelled)

    def await_response(
        self,
        signature: str,
        timeout: float | None = None,
    ) -> Any:
        """Wait for and return one transient signed response.

        Failed requests still return their normalized response. Cancellation is a
        control-plane outcome and raises so the caller can unwind immediately.
        """

        with self._changed:
            request = self._require(signature)
            ready = self._changed.wait_for(
                lambda: request.status in self._TERMINAL,
                timeout=timeout,
            )
            if not ready:
                raise TimeoutError(f"Timed out waiting for runtime response: {signature}")
            if request.status == "cancelled":
                raise RuntimeError(f"Runtime request was cancelled: {signature}")
            return request.response

    def get(self, signature: str) -> RuntimeRequest:
        """Return one transient request state."""

        with self._lock:
            return self._require(signature)

    def pending_count(self) -> int:
        """Return the number of planned or dispatched requests."""

        with self._lock:
            return sum(
                request.status not in self._TERMINAL
                for request in self._requests.values()
            )

    def forget(self, signatures: tuple[str, ...]) -> None:
        """Discard terminal request state after its caller consumed responses."""

        with self._lock:
            non_terminal = [
                signature
                for signature in signatures
                if signature in self._requests
                and self._requests[signature].status not in self._TERMINAL
            ]
            if non_terminal:
                raise RuntimeError(
                    "Cannot forget non-terminal runtime requests: "
                    + ", ".join(non_terminal)
                )
            for signature in signatures:
                self._requests.pop(signature, None)

    def _cancel_dependents_locked(self, signature: str) -> None:
        """Recursively cancel requests whose prerequisite was cancelled.

        Only cancellation reaches here. A prerequisite that ran and failed closes
        normally and leaves its dependents runnable.
        """

        for request in self._requests.values():
            if signature not in request.depends_on or request.status in self._TERMINAL:
                continue
            request.status = "cancelled"
            self._cancel_dependents_locked(request.signature)

    def _require(self, signature: str) -> RuntimeRequest:
        """Return a request or raise a useful routing error."""

        try:
            return self._requests[signature]
        except KeyError as exc:
            raise KeyError(f"Unknown runtime request signature: {signature}") from exc
