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


def build_tool_exec_request(
    exec_id: str,
    tool_call_id: str,
    tool_name: str,
    arguments: dict[str, Any],
    session_id: str,
    run_id: str,
    stream_id: str | None = None,
    request_id: str | None = None,
) -> ProtocolMessage:
    """Build the internal runtime→orchestration request to execute one tool.

    This message travels the InterfaceIO input plane like any inbound request, but
    its `source` is `agent_runtime` rather than a frontend. It is an internal
    orchestration↔runtime contract, not part of the external UI surface.
    """

    return ProtocolMessage(
        schema_version="0.1",
        type="request.tool.exec",
        id=new_message_id("rt"),
        timestamp=utc_now_iso(),
        direction="runtime_to_orchestration",
        request_id=request_id,
        session_id=session_id,
        run_id=run_id,
        source="agent_runtime",
        data={
            "exec_id": exec_id,
            "tool_call_id": tool_call_id,
            "tool_name": tool_name,
            "arguments": arguments,
            "stream_id": stream_id,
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


def build_busy_signal(
    request: ProtocolMessage,
    session_id: str | None = None,
    active_run_id: str | None = None,
    summary: str = "The session is busy with an active run.",
) -> ProtocolMessage:
    """Build the busy signal returned when a session already has an active run.

    This is a first-reply signal, like `signal.accepted` and `signal.error`. The
    always-on core returns it instead of accepting a second concurrent run for
    the same session, so the client can surface a busy state without assuming the
    backend stalled.
    """

    data: dict[str, Any] = {
        "request_type": request.type,
        "status": "busy",
        "summary": summary,
    }
    if active_run_id:
        data["active_run_id"] = active_run_id

    return ProtocolMessage(
        schema_version="0.1",
        type="signal.busy",
        id=new_message_id("be"),
        timestamp=utc_now_iso(),
        direction="backend_to_ui",
        request_id=request.request_id,
        session_id=session_id or request.session_id,
        run_id=active_run_id or request.run_id,
        source="backend",
        data=data,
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


def build_secret_status_event(
    request: ProtocolMessage,
    secret_name: str,
    is_set: bool,
    masked: str | None = None,
) -> ProtocolMessage:
    """Build an event reporting whether a named secret is available.

    The raw secret value is never included. Only presence and a masked view are
    returned so a client can confirm a key is set without receiving it.
    """

    return ProtocolMessage(
        schema_version="0.1",
        type="event.secret.status",
        id=new_message_id("be"),
        timestamp=utc_now_iso(),
        direction="backend_to_ui",
        request_id=request.request_id,
        session_id=request.session_id,
        source="backend",
        data={
            "secret_name": secret_name,
            "is_set": is_set,
            "masked": masked,
        },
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


def build_session_updated_event(
    request: ProtocolMessage,
    session_id: str,
    title: str,
    session_config: dict[str, Any],
    session_metadata: dict[str, Any] | None = None,
    title_source: str = "backend",
) -> ProtocolMessage:
    """Build an event describing updated session metadata."""

    data: dict[str, Any] = {
        "title": title,
        "title_source": title_source,
    }
    agent_category = session_config.get("agent_category")
    if isinstance(agent_category, str) and agent_category:
        data["agent_category"] = agent_category
    instruction_names = session_config.get("instruction_names")
    if isinstance(instruction_names, list):
        data["instruction_names"] = [item for item in instruction_names if isinstance(item, str)]
    if isinstance(session_metadata, dict) and session_metadata:
        data["session_metadata"] = session_metadata

    return ProtocolMessage(
        schema_version="0.1",
        type="event.session.updated",
        id=new_message_id("be"),
        timestamp=utc_now_iso(),
        direction="backend_to_ui",
        request_id=request.request_id,
        session_id=session_id,
        source="backend",
        data=data,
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


def build_agent_inference_event(
    request: ProtocolMessage,
    session_id: str,
    run_id: str,
    phase: str,
    outcome: str | None = None,
) -> ProtocolMessage:
    """Build an agent inference lifecycle event."""

    data: dict[str, Any] = {"phase": phase}
    if outcome:
        data["outcome"] = outcome

    return ProtocolMessage(
        schema_version="0.1",
        type="event.agent.inference",
        id=new_message_id("be"),
        timestamp=utc_now_iso(),
        direction="backend_to_ui",
        request_id=request.request_id,
        session_id=session_id,
        run_id=run_id,
        source="backend",
        data=data,
    )


def build_subagent_started_event(
    request: ProtocolMessage,
    parent_session_id: str,
    parent_run_id: str,
    parent_tool_call_id: str,
    subagent_session_id: str,
    subagent_type: str,
    task: str | None = None,
) -> ProtocolMessage:
    """Build an event marking the start of a delegated subagent run.

    The subagent reuses the runtime on its own isolated session, so its inner
    activity is emitted through the normal run/inference/tool events carrying
    `subagent_session_id`. This bracket event ties that nested session back to the
    delegating tool call so a client can group and indent it.
    """

    data: dict[str, Any] = {
        "subagent_type": subagent_type,
        "subagent_session_id": subagent_session_id,
        "parent_run_id": parent_run_id,
        "parent_tool_call_id": parent_tool_call_id,
    }
    if task:
        data["task"] = task

    return ProtocolMessage(
        schema_version="0.1",
        type="event.subagent.started",
        id=new_message_id("be"),
        timestamp=utc_now_iso(),
        direction="backend_to_ui",
        request_id=request.request_id,
        session_id=parent_session_id,
        run_id=parent_run_id,
        source="subagent",
        data=data,
    )


def build_subagent_completed_event(
    request: ProtocolMessage,
    parent_session_id: str,
    parent_run_id: str,
    parent_tool_call_id: str,
    subagent_session_id: str,
    subagent_type: str,
    tool_calls: int,
    reference_count: int,
    confidence: float,
) -> ProtocolMessage:
    """Build an event marking a completed delegated subagent run."""

    return ProtocolMessage(
        schema_version="0.1",
        type="event.subagent.completed",
        id=new_message_id("be"),
        timestamp=utc_now_iso(),
        direction="backend_to_ui",
        request_id=request.request_id,
        session_id=parent_session_id,
        run_id=parent_run_id,
        source="subagent",
        data={
            "subagent_type": subagent_type,
            "subagent_session_id": subagent_session_id,
            "parent_run_id": parent_run_id,
            "parent_tool_call_id": parent_tool_call_id,
            "tool_calls": tool_calls,
            "reference_count": reference_count,
            "confidence": confidence,
        },
    )


def build_subagent_failed_event(
    request: ProtocolMessage,
    parent_session_id: str,
    parent_run_id: str,
    parent_tool_call_id: str,
    subagent_session_id: str,
    subagent_type: str,
    error: str,
) -> ProtocolMessage:
    """Build an event marking a failed delegated subagent run."""

    return ProtocolMessage(
        schema_version="0.1",
        type="event.subagent.failed",
        id=new_message_id("be"),
        timestamp=utc_now_iso(),
        direction="backend_to_ui",
        request_id=request.request_id,
        session_id=parent_session_id,
        run_id=parent_run_id,
        source="subagent",
        data={
            "subagent_type": subagent_type,
            "subagent_session_id": subagent_session_id,
            "parent_run_id": parent_run_id,
            "parent_tool_call_id": parent_tool_call_id,
            "error": error,
        },
    )


def build_tool_call_requested_event(
    request: ProtocolMessage,
    session_id: str,
    run_id: str,
    tool_call_id: str,
    tool_name: str,
    arguments: dict[str, Any],
    agent_message: str | None,
    requires_confirmation: bool,
    confirmation_options: list[str] | None = None,
) -> ProtocolMessage:
    """Build an event describing one tool call requested by the agent."""

    data: dict[str, Any] = {
        "tool_call_id": tool_call_id,
        "tool_name": tool_name,
        "arguments": arguments,
        "requires_confirmation": requires_confirmation,
    }
    if agent_message:
        data["agent_message"] = agent_message
    if confirmation_options:
        data["confirmation_options"] = confirmation_options

    return ProtocolMessage(
        schema_version="0.1",
        type="event.tool.call_requested",
        id=new_message_id("be"),
        timestamp=utc_now_iso(),
        direction="backend_to_ui",
        request_id=request.request_id,
        session_id=session_id,
        run_id=run_id,
        source="backend",
        data=data,
    )


def build_tool_started_event(
    request: ProtocolMessage,
    session_id: str,
    run_id: str,
    tool_call_id: str,
    tool_name: str,
    stream_id: str | None = None,
) -> ProtocolMessage:
    """Build an event for the moment a tool starts executing."""

    data: dict[str, Any] = {
        "tool_call_id": tool_call_id,
        "tool_name": tool_name,
    }
    if stream_id:
        data["stream_id"] = stream_id

    return ProtocolMessage(
        schema_version="0.1",
        type="event.tool.started",
        id=new_message_id("be"),
        timestamp=utc_now_iso(),
        direction="backend_to_ui",
        request_id=request.request_id,
        session_id=session_id,
        run_id=run_id,
        source="backend",
        data=data,
    )


def build_tool_completed_event(
    request: ProtocolMessage,
    session_id: str,
    run_id: str,
    tool_call_id: str,
    tool_name: str,
    return_code: int | None,
    stream_id: str | None = None,
) -> ProtocolMessage:
    """Build an event for one completed tool execution."""

    data: dict[str, Any] = {
        "tool_call_id": tool_call_id,
        "tool_name": tool_name,
        "return_code": return_code,
    }
    if stream_id:
        data["stream_id"] = stream_id

    return ProtocolMessage(
        schema_version="0.1",
        type="event.tool.completed",
        id=new_message_id("be"),
        timestamp=utc_now_iso(),
        direction="backend_to_ui",
        request_id=request.request_id,
        session_id=session_id,
        run_id=run_id,
        source="backend",
        data=data,
    )


def build_tool_failed_event(
    request: ProtocolMessage,
    session_id: str,
    run_id: str,
    tool_call_id: str,
    tool_name: str,
    error: str,
    stream_id: str | None = None,
) -> ProtocolMessage:
    """Build an event for one failed tool execution."""

    data: dict[str, Any] = {
        "tool_call_id": tool_call_id,
        "tool_name": tool_name,
        "error": error,
    }
    if stream_id:
        data["stream_id"] = stream_id

    return ProtocolMessage(
        schema_version="0.1",
        type="event.tool.failed",
        id=new_message_id("be"),
        timestamp=utc_now_iso(),
        direction="backend_to_ui",
        request_id=request.request_id,
        session_id=session_id,
        run_id=run_id,
        source="backend",
        data=data,
    )
