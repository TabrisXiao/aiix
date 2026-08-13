"""Backend-owned pause/resume state for confirmation-required tool calls."""

from __future__ import annotations

import threading
from collections import deque
from dataclasses import dataclass
from typing import TYPE_CHECKING

from aiix.domain.protocol import utc_now_iso
from aiix.runtime.agent import ToolApprovalDecision, ToolCallRequest

if TYPE_CHECKING:
    from aiix.orchestration.session_service import SessionService
    from aiix.runtime.cancellation import CancellationToken


@dataclass(slots=True)
class _PendingToolConfirmation:
    request: ToolCallRequest
    ready: threading.Event
    decision: ToolApprovalDecision | None = None


class ToolConfirmationBroker:
    """Own pending interactions and wake paused agent workers by signature."""

    def __init__(self, session_service: "SessionService") -> None:
        self._session_service = session_service
        self._lock = threading.RLock()
        self._pending: dict[tuple[str, str], _PendingToolConfirmation] = {}
        self._resolved: set[tuple[str, str]] = set()
        self._resolved_order: deque[tuple[str, str]] = deque()

    def register(self, request: ToolCallRequest) -> None:
        """Durably register a pending interaction before it is exposed to a UI."""

        key = (request.session_id, request.signature)
        with self._lock:
            if key in self._pending:
                raise RuntimeError(
                    f"Tool confirmation is already pending: {request.signature}"
                )
            if key in self._resolved:
                raise RuntimeError(
                    f"Tool confirmation signature was already used: {request.signature}"
                )
            pending = _PendingToolConfirmation(request, threading.Event())
            self._pending[key] = pending
            try:
                self._session_service.set_pending_tool_interaction(
                    request.session_id,
                    request.signature,
                    {
                        "signature": request.signature,
                        "runtime_id": request.runtime_id,
                        "turn_signature": request.turn_signature,
                        "tool_name": request.tool_name,
                        "arguments": dict(request.arguments),
                        "confirmation_options": list(request.confirmation_options),
                        "status": "waiting_instruction",
                        "requested_at": utc_now_iso(),
                    },
                )
            except BaseException:
                self._pending.pop(key, None)
                raise

    def wait(
        self,
        request: ToolCallRequest,
        cancellation: "CancellationToken | None" = None,
    ) -> ToolApprovalDecision:
        """Wait until the frontend resolves, or runtime cancellation rejects, a call."""

        key = (request.session_id, request.signature)
        with self._lock:
            pending = self._pending.get(key)
        if pending is None:
            raise RuntimeError(f"Tool confirmation is not pending: {request.signature}")

        remove_cancel = (
            cancellation.add_callback(
                lambda: self._cancel(key, "Tool confirmation cancelled with its runtime.")
            )
            if cancellation is not None
            else lambda: None
        )
        try:
            pending.ready.wait()
        finally:
            remove_cancel()
        with self._lock:
            decision = pending.decision
            self._pending.pop(key, None)
            self._remember_resolved(key)
        self._session_service.clear_pending_tool_interaction(
            request.session_id,
            request.signature,
            outcome=("approved" if decision and decision.approved else "rejected"),
            message=(decision.message if decision is not None else None),
        )
        return decision or ToolApprovalDecision(
            approved=False,
            message="Tool confirmation ended without a decision.",
        )

    def resolve(
        self,
        session_id: str,
        signature: str,
        decision: str,
        message: str | None = None,
    ) -> str:
        """Resolve one pending interaction; return accepted/unknown/stale/invalid."""

        key = (session_id, signature)
        normalized = decision.strip().lower()
        if normalized not in {"approve", "reject"}:
            return "invalid"
        with self._lock:
            pending = self._pending.get(key)
            if pending is None:
                return "stale" if key in self._resolved else "unknown"
            if pending.decision is not None:
                return "stale"
            options = {item.strip().lower() for item in pending.request.confirmation_options}
            if options and normalized not in options:
                return "invalid"
            pending.decision = ToolApprovalDecision(
                approved=normalized == "approve",
                message=message,
            )
            pending.ready.set()
            return "accepted"

    def cancel_all(self, message: str) -> None:
        """Reject every waiter during orchestrator shutdown."""

        with self._lock:
            keys = tuple(self._pending)
        for key in keys:
            self._cancel(key, message)

    def _cancel(self, key: tuple[str, str], message: str) -> None:
        with self._lock:
            pending = self._pending.get(key)
            if pending is None or pending.decision is not None:
                return
            pending.decision = ToolApprovalDecision(False, message)
            pending.ready.set()

    def _remember_resolved(self, key: tuple[str, str]) -> None:
        """Keep enough recent identities for stale-reply errors without leaking."""

        if key in self._resolved:
            return
        self._resolved.add(key)
        self._resolved_order.append(key)
        while len(self._resolved_order) > 2048:
            self._resolved.discard(self._resolved_order.popleft())
