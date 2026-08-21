"""Typed orchestrator-owned routing for runtime control and signed replies."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Callable

from aiix.domain.models import RuntimeRecord
from aiix.domain.protocol import utc_now_iso
from aiix.runtime.runtime_object import (
    RuntimeInstruction,
    RuntimeSnapshot,
)
from aiix.runtime.runtime_registry import RuntimeRegistry


class RuntimeMessageType(Enum):
    """Identify the initial in-process runtime control protocol."""

    STATUS_GET = "runtime.status.get"
    CANCEL = "runtime.cancel"
    RESULT = "runtime.result"

    STATUS = "runtime.status"
    ACCEPTED = "runtime.accepted"
    ERROR = "runtime.error"
    NOT_FOUND = "runtime.not_found"


@dataclass(slots=True, frozen=True)
class RuntimeEmpty:
    """Represent a runtime message with no body fields."""


@dataclass(slots=True, frozen=True)
class RuntimeCancel:
    """Request cancellation of a runtime or only its current operations."""

    reason: str = "runtime cancelled"
    terminate: bool = True


@dataclass(slots=True, frozen=True)
class RuntimeResult:
    """Carry one transient signed response back to its requesting runtime.

    A request may receive several responses. `final` states a fact about the work —
    whether this response closes the request — and never instructs the receiver what
    to do about it; that policy belongs to the receiving runtime.
    """

    value: Any
    success: bool
    final: bool = True


@dataclass(slots=True, frozen=True)
class RuntimeStatus:
    """Return either a live snapshot or the durable terminal record."""

    value: RuntimeSnapshot | RuntimeRecord


@dataclass(slots=True, frozen=True)
class RuntimeAccepted:
    """Confirm that one runtime control message was applied."""

    action: str


@dataclass(slots=True, frozen=True)
class RuntimeRouteError:
    """Explain a rejected or unresolved runtime route."""

    message: str


RuntimePayload = (
    RuntimeEmpty
    | RuntimeCancel
    | RuntimeResult
    | RuntimeStatus
    | RuntimeAccepted
    | RuntimeRouteError
)


@dataclass(slots=True, frozen=True)
class RuntimeMessage:
    """Envelope one command or reply in the internal runtime protocol."""

    message_type: RuntimeMessageType
    source_runtime_id: str | None
    target_runtime_id: str
    session_id: str
    signature: str
    payload: RuntimePayload = field(default_factory=RuntimeEmpty)
    created_at: str = field(default_factory=utc_now_iso)


class RuntimeRouter:
    """Validate and route runtime messages through orchestrator-owned state.

    Runtime modules never receive another runtime's object or mailbox. The
    orchestrator owns this router, which resolves identities through the
    registry, enforces session scope, and echoes the request signature in every
    reply. Runtime results remain transient in the requesting runtime's request
    controller and are never persisted in ``RuntimeRecord``.
    """

    def __init__(self, registry: RuntimeRegistry) -> None:
        """Store the sole live/durable runtime identity resolver."""

        self._registry = registry

    def route(self, message: RuntimeMessage) -> RuntimeMessage:
        """Apply one command and return a typed, signature-preserving reply.

        Queries and control only. Delivering a package to a runtime's inbox is a
        port's job — the router bypassed the port tap, so a package sent this way was
        invisible to developer mode, and "ports are the only conduit" was not true
        while this path existed. `Port.send(..., on_queued=...)` carries the ordering
        guarantee that lived here.
        """

        invalid = self._validate_envelope(message)
        if invalid is not None:
            return self._reply(message, RuntimeMessageType.ERROR, invalid)

        source_error = self._validate_source(message)
        if source_error is not None:
            return self._reply(message, RuntimeMessageType.ERROR, source_error)

        target_state = self._registry.snapshot(message.target_runtime_id)
        if target_state is None:
            return self._reply(
                message,
                RuntimeMessageType.NOT_FOUND,
                RuntimeRouteError(
                    f"Runtime was not found: {message.target_runtime_id}"
                ),
            )
        # The *owning* session: a job carries none of its own (`D7`) and belongs to
        # the agent it reports to. Comparing the bare field would refuse every message
        # to a job as cross-session, which is the opposite of what this guard is for.
        if self._registry.owning_session_id(message.target_runtime_id) != (
            message.session_id
        ):
            return self._reply(
                message,
                RuntimeMessageType.ERROR,
                RuntimeRouteError("Cross-session runtime routing is not allowed."),
            )

        if message.message_type is RuntimeMessageType.STATUS_GET:
            if not isinstance(message.payload, RuntimeEmpty):
                return self._invalid_payload(message, "RuntimeEmpty")
            return self._reply(
                message,
                RuntimeMessageType.STATUS,
                RuntimeStatus(target_state),
            )

        target = self._registry.get(message.target_runtime_id)
        if target is None:
            return self._reply(
                message,
                RuntimeMessageType.ERROR,
                RuntimeRouteError(
                    f"Runtime is no longer active: {message.target_runtime_id} "
                    f"({target_state.status})"
                ),
            )

        try:
            if message.message_type is RuntimeMessageType.CANCEL:
                if not isinstance(message.payload, RuntimeCancel):
                    return self._invalid_payload(message, "RuntimeCancel")
                cancelled = self._registry.cancel_runtime(
                    message.target_runtime_id,
                    message.payload.reason,
                    terminate=message.payload.terminate,
                )
                if not cancelled:
                    raise RuntimeError(
                        f"Runtime is no longer active: {message.target_runtime_id}"
                    )
                return self._reply(
                    message,
                    RuntimeMessageType.ACCEPTED,
                    RuntimeAccepted("cancel"),
                )

            if message.message_type is RuntimeMessageType.RESULT:
                if not isinstance(message.payload, RuntimeResult):
                    return self._invalid_payload(message, "RuntimeResult")
                target.requests.respond(
                    message.signature,
                    message.payload.value,
                    final=message.payload.final,
                    success=message.payload.success,
                )
                return self._reply(
                    message,
                    RuntimeMessageType.ACCEPTED,
                    RuntimeAccepted("result"),
                )
        except (KeyError, RuntimeError, ValueError) as exc:
            return self._reply(
                message,
                RuntimeMessageType.ERROR,
                RuntimeRouteError(str(exc)),
            )

        return self._reply(
            message,
            RuntimeMessageType.ERROR,
            RuntimeRouteError(
                f"Unsupported runtime command: {message.message_type.value}"
            ),
        )

    def _validate_envelope(self, message: RuntimeMessage) -> RuntimeRouteError | None:
        """Reject incomplete identities before consulting runtime state."""

        if not message.target_runtime_id:
            return RuntimeRouteError("A target_runtime_id is required.")
        if not message.session_id:
            return RuntimeRouteError("A session_id is required.")
        if not message.signature:
            return RuntimeRouteError("A signature is required.")
        return None

    def _validate_source(self, message: RuntimeMessage) -> RuntimeRouteError | None:
        """Require an internal source to exist, and to share the session when it has one.

        A source with **no session of its own is not cross-session** — it is
        session-agnostic. The orchestrator's shared tool runtime belongs to no session
        (`D7`) and serves every one of them, so comparing its absent session against the
        message's rejects exactly the traffic it exists to carry. The check still does
        its job between two session-scoped runtimes, which is what it was for.
        """

        if message.source_runtime_id is None:
            return None
        source = self._registry.snapshot(message.source_runtime_id)
        if source is None:
            return RuntimeRouteError(
                f"Source runtime was not found: {message.source_runtime_id}"
            )
        if source.session_id is not None and source.session_id != message.session_id:
            return RuntimeRouteError("Cross-session runtime routing is not allowed.")
        return None

    def _invalid_payload(
        self,
        message: RuntimeMessage,
        expected: str,
    ) -> RuntimeMessage:
        """Return a typed invalid-payload reply."""

        return self._reply(
            message,
            RuntimeMessageType.ERROR,
            RuntimeRouteError(
                f"{message.message_type.value} requires payload {expected}."
            ),
        )

    @staticmethod
    def _reply(
        request: RuntimeMessage,
        message_type: RuntimeMessageType,
        payload: RuntimePayload,
    ) -> RuntimeMessage:
        """Build a reply that reverses the route and echoes the signature."""

        return RuntimeMessage(
            message_type=message_type,
            source_runtime_id=request.target_runtime_id,
            target_runtime_id=(
                request.source_runtime_id or request.target_runtime_id
            ),
            session_id=request.session_id,
            signature=request.signature,
            payload=payload,
        )
