"""Protocol models and helpers for the aiix stdio backend."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4


def utc_now_iso() -> str:
    """Return the current UTC timestamp in ISO 8601 format."""

    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def new_message_id(prefix: str) -> str:
    """Create a simple prefixed unique identifier for protocol messages."""

    return f"{prefix}_{uuid4().hex[:12]}"


@dataclass(slots=True)
class ProtocolMessage:
    """Represent one message in the shared backend protocol envelope."""

    schema_version: str
    type: str
    id: str
    timestamp: str
    direction: str
    data: dict[str, Any] = field(default_factory=dict)
    request_id: str | None = None
    session_id: str | None = None
    run_id: str | None = None
    sequence: int | None = None
    source: str | None = None

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "ProtocolMessage":
        """Parse one protocol message from a dictionary.

        This keeps validation intentionally light in the prototype while still
        checking the fields the contract depends on most.
        """

        required_fields = ["schema_version", "type", "id", "timestamp", "direction", "data"]
        missing = [field_name for field_name in required_fields if field_name not in payload]
        if missing:
            raise ValueError(f"Missing required protocol fields: {', '.join(missing)}")

        if not isinstance(payload["data"], dict):
            raise ValueError("Protocol field 'data' must be an object.")

        return cls(
            schema_version=str(payload["schema_version"]),
            type=str(payload["type"]),
            id=str(payload["id"]),
            timestamp=str(payload["timestamp"]),
            direction=str(payload["direction"]),
            data=dict(payload["data"]),
            request_id=payload.get("request_id"),
            session_id=payload.get("session_id"),
            run_id=payload.get("run_id"),
            sequence=payload.get("sequence"),
            source=payload.get("source"),
        )

    def to_dict(self) -> dict[str, Any]:
        """Convert the protocol message into a dictionary.

        Fields with `None` are removed to keep the on-the-wire payload compact.
        """

        return {key: value for key, value in asdict(self).items() if value is not None}

    @classmethod
    def build_standalone_error(cls, code: str, message: str) -> "ProtocolMessage":
        """Create an uncorrelated backend error for malformed input."""

        return cls(
            schema_version="0.1",
            type="signal.error",
            id=new_message_id("be"),
            timestamp=utc_now_iso(),
            direction="backend_to_ui",
            source="backend",
            data={
                "request_type": "unknown",
                "status": "error",
                "code": code,
                "message": message,
                "recoverable": True,
            },
        )


def build_signal_accepted(
    request: ProtocolMessage,
    session_id: str | None = None,
    run_id: str | None = None,
    summary: str = "Request accepted.",
) -> ProtocolMessage:
    """Build the required acceptance signal for a valid request."""

    return ProtocolMessage(
        schema_version="0.1",
        type="signal.accepted",
        id=new_message_id("be"),
        timestamp=utc_now_iso(),
        direction="backend_to_ui",
        request_id=request.request_id,
        session_id=session_id or request.session_id,
        run_id=run_id or request.run_id,
        source="backend",
        data={
            "request_type": request.type,
            "status": "accepted",
            "summary": summary,
        },
    )


def build_error_signal(
    request: ProtocolMessage,
    code: str,
    message: str,
    recoverable: bool,
) -> ProtocolMessage:
    """Build the required error signal for a rejected request."""

    return ProtocolMessage(
        schema_version="0.1",
        type="signal.error",
        id=new_message_id("be"),
        timestamp=utc_now_iso(),
        direction="backend_to_ui",
        request_id=request.request_id,
        session_id=request.session_id,
        run_id=request.run_id,
        source="backend",
        data={
            "request_type": request.type,
            "status": "error",
            "code": code,
            "message": message,
            "recoverable": recoverable,
        },
    )


def build_backend_status_event(request: ProtocolMessage, status: str) -> ProtocolMessage:
    """Build a simple backend status event after a successful status check."""

    return ProtocolMessage(
        schema_version="0.1",
        type="event.backend.status",
        id=new_message_id("be"),
        timestamp=utc_now_iso(),
        direction="backend_to_ui",
        request_id=request.request_id,
        session_id=request.session_id,
        source="backend",
        data={"status": status},
    )


def build_session_status_event(
    request: ProtocolMessage,
    session_id: str,
    status: str,
) -> ProtocolMessage:
    """Build a session lifecycle event."""

    return ProtocolMessage(
        schema_version="0.1",
        type="event.session.status",
        id=new_message_id("be"),
        timestamp=utc_now_iso(),
        direction="backend_to_ui",
        request_id=request.request_id,
        session_id=session_id,
        source="backend",
        data={"status": status},
    )


def build_run_status_event(
    request: ProtocolMessage,
    session_id: str,
    run_id: str,
    status: str,
) -> ProtocolMessage:
    """Build a run status event."""

    return ProtocolMessage(
        schema_version="0.1",
        type="event.run.status",
        id=new_message_id("be"),
        timestamp=utc_now_iso(),
        direction="backend_to_ui",
        request_id=request.request_id,
        session_id=session_id,
        run_id=run_id,
        source="backend",
        data={"status": status},
    )


def build_run_response_event(
    request: ProtocolMessage,
    session_id: str,
    run_id: str,
    content: str,
    mode: str = "final",
) -> ProtocolMessage:
    """Build a run response event."""

    return ProtocolMessage(
        schema_version="0.1",
        type="event.run.response",
        id=new_message_id("be"),
        timestamp=utc_now_iso(),
        direction="backend_to_ui",
        request_id=request.request_id,
        session_id=session_id,
        run_id=run_id,
        source="backend",
        data={"mode": mode, "content": content},
    )
