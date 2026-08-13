"""Transient dependency planning for requests issued by a runtime."""

from __future__ import annotations

import threading
from dataclasses import dataclass
from typing import Any

from aiix.runtime.runtime_scheduler import RuntimeMailboxFullError


@dataclass(slots=True)
class RuntimeRequest:
    """Track one signed child request without persisting its response."""

    signature: str
    payload: Any
    depends_on: tuple[str, ...]
    status: str = "planned"
    response: Any = None


class RuntimeRequestController:
    """Plan dependencies and completion policy on the requesting-runtime side.

    The orchestrator only routes signed requests. This controller deliberately
    lives with the requesting runtime because only that runtime knows whether
    two requests are independent, ordered, or should be cancelled together.
    Responses are transient and are never copied into ``RuntimeRecord``.
    """

    _TERMINAL = {"succeeded", "failed", "cancelled"}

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
        """Return planned requests whose dependencies all succeeded."""

        with self._lock:
            return tuple(
                request
                for request in self._requests.values()
                if request.status == "planned"
                and all(
                    self._requests[dependency].status == "succeeded"
                    for dependency in request.depends_on
                )
            )

    def mark_dispatched(self, signature: str) -> None:
        """Mark one ready request as handed to the orchestrator."""

        with self._lock:
            request = self._require(signature)
            if request.status != "planned":
                raise RuntimeError(
                    f"Runtime request is not planned: {signature} ({request.status})"
                )
            if not all(
                self._requests[dependency].status == "succeeded"
                for dependency in request.depends_on
            ):
                raise RuntimeError(f"Runtime request dependencies are not ready: {signature}")
            request.status = "dispatched"

    def complete(self, signature: str, response: Any, *, success: bool) -> None:
        """Record a transient response and unblock or invalidate dependents."""

        with self._lock:
            request = self._require(signature)
            if request.status not in {"planned", "dispatched"}:
                raise RuntimeError(
                    f"Runtime request is already terminal: {signature} ({request.status})"
                )
            request.response = response
            request.status = "succeeded" if success else "failed"
            if not success:
                self._cancel_dependents_locked(signature)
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
        """Recursively cancel requests whose prerequisite cannot succeed."""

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
