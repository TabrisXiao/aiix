"""The typed event contract carried by the `EventBus`.

Every item crossing the bus is an `Event`: a small frozen, slotted envelope with a
closed `EventType`, a `Source` signature, and a typed `Payload`. This replaces the
free-form protocol dicts; see `docs/event-communication-contract.md` for the
canonical contract and `EventContract.md` for implementation rationale.

Message families (by role):

- ``request.*`` — inbound: a party asks the orchestrator to act.
- ``signal.*``  — outbound workflow-activity indicators: handshakes, status/lifecycle
  enums, and progress. A signal indicates *what the workflow is doing*.
- ``info.*``    — outbound content carriers: the actual message the client consumes
  as the result (today ``info.run.response``).
- ``stream.chunk`` — outbound streamed tool stdout/stderr.

Everything here is `slots=True, frozen=True`: no per-instance ``__dict__``, cheap to
allocate, hashable, and safe to share across the dispatch loop, run workers, and tool
executors without copying.
"""

from __future__ import annotations

from dataclasses import dataclass, field, fields as dataclass_fields, is_dataclass
from enum import Enum
from typing import Any


class Source(Enum):
    """Which module produced the event (the `source` signature)."""

    FRONTEND = "frontend"
    AGENT_RUNTIME = "agent_runtime"
    ORCHESTRATOR = "orchestrator"
    SUBAGENT = "subagent"


class EventType(Enum):
    """The closed set of contract types. `.value` is the stable wire string."""

    # -- inbound requests (source: FRONTEND) --
    WORKSPACE_INIT = "request.workspace.init"
    STATUS_CHECK = "request.backend.status_check"
    SESSION_CREATE = "request.session.create"
    SESSION_LIST = "request.session.list"
    SESSION_RESUME = "request.session.resume"
    SESSION_CONFIG_UPDATE = "request.session.update_config"
    SESSION_STOP = "request.session.stop"
    RUN_MESSAGE = "request.run.message"
    RUN_STOP = "request.run.stop"
    SECRET_SET = "request.secret.set"
    SECRET_STATUS_REQUEST = "request.secret.status"
    TOOL_CONFIRM = "request.tool.confirm"
    # -- inbound (source: AGENT_RUNTIME) --
    TOOL_EXEC = "request.tool.exec"

    # -- outbound signals: handshake (exactly one first reply per request) --
    ACCEPTED = "signal.accepted"
    BUSY = "signal.busy"
    ERROR = "signal.error"
    # -- outbound signals: status / lifecycle / progress indicators --
    WORKSPACE_STATUS = "signal.workspace.status"
    BACKEND_STATUS = "signal.backend.status"
    SECRET_STATUS = "signal.secret.status"
    SESSION_STATUS = "signal.session.status"
    SESSION_UPDATED = "signal.session.updated"
    RUN_STATUS = "signal.run.status"
    AGENT_INFERENCE = "signal.agent.inference"
    TOOL_CALL_REQUESTED = "signal.tool.call_requested"
    TOOL_STARTED = "signal.tool.started"
    TOOL_COMPLETED = "signal.tool.completed"
    TOOL_FAILED = "signal.tool.failed"
    SUBAGENT_STARTED = "signal.subagent.started"
    SUBAGENT_COMPLETED = "signal.subagent.completed"
    SUBAGENT_FAILED = "signal.subagent.failed"

    # -- outbound info: content the client consumes as the result --
    SESSION_CATALOG = "info.session.catalog"
    SESSION_RESUMED = "info.session.resumed"
    RUN_RESPONSE = "info.run.response"

    # -- stream plane --
    STREAM_CHUNK = "stream.chunk"

    @property
    def is_emergency(self) -> bool:
        """Return whether this type must ride the bus's emergency plane."""

        return self is EventType.RUN_STOP


class Payload:
    """Marker base; every concrete payload is a frozen, slotted dataclass."""

    __slots__ = ()


# -- Inbound request payloads -------------------------------------------------


@dataclass(slots=True, frozen=True)
class Empty(Payload):
    """Payload for events whose envelope already carries everything."""


@dataclass(slots=True, frozen=True)
class WorkspaceInit(Payload):
    """Establish the orchestrator's workspace at a local folder path.

    Sent once during startup, before any other request. The orchestrator creates the
    folder structure, loads its `core` config, and binds its services to it.
    """

    path: str


@dataclass(slots=True, frozen=True)
class WorkspaceStatus(Payload):
    """The workspace is ready, with the resolved paths the orchestrator will use."""

    status: str
    root: str
    paths: dict[str, str] = field(default_factory=dict)


@dataclass(slots=True, frozen=True)
class SessionCreate(Payload):
    """Create a session; `session_config` is an open, user-supplied override map."""

    title: str | None = None
    session_config: dict[str, Any] | None = None
    workspace: str | None = None


@dataclass(slots=True, frozen=True)
class SessionResume(Payload):
    """Resume one durable session selected by its stable identifier."""

    session_id: str


@dataclass(slots=True, frozen=True)
class SessionConfigUpdate(Payload):
    """Merge safe settings into an existing session configuration."""

    session_config: dict[str, Any]


@dataclass(slots=True, frozen=True)
class RunMessage(Payload):
    """One conversation turn. The hot path: only the user's text.

    The session (and its config) is created ahead of time, so the turn references it
    through the envelope's `session_id`.
    """

    content: str


@dataclass(slots=True, frozen=True)
class SecretSet(Payload):
    """Store or clear a provider key. An empty/blank `value` clears it."""

    value: str | None = None
    secret_name: str | None = None


@dataclass(slots=True, frozen=True)
class SecretStatusRequest(Payload):
    """Ask whether a named secret is available."""

    secret_name: str | None = None


@dataclass(slots=True, frozen=True)
class ToolConfirm(Payload):
    """Answer a confirmation-required tool call."""

    tool_call_id: str
    decision: str
    message: str | None = None


@dataclass(slots=True, frozen=True)
class ToolExec(Payload):
    """The runtime asking the orchestrator to execute one tool (inversion).

    `arguments` stays an open dict because each tool defines its own schema.
    """

    exec_id: str
    tool_call_id: str
    tool_name: str
    arguments: dict[str, Any] = field(default_factory=dict)
    agent_id: str = ""
    workspace: str = ""
    stream_id: str | None = None


# -- Outbound signal payloads -------------------------------------------------


@dataclass(slots=True, frozen=True)
class Accepted(Payload):
    """The request was accepted and will be processed."""

    request_type: str
    summary: str = "Request accepted."
    status: str = "accepted"


@dataclass(slots=True, frozen=True)
class Busy(Payload):
    """The target session already has an active run, so the turn did not start."""

    request_type: str
    summary: str = "The session is busy with an active run."
    active_run_id: str | None = None
    status: str = "busy"


@dataclass(slots=True, frozen=True)
class Error(Payload):
    """The request was rejected or failed."""

    request_type: str
    code: str
    message: str
    recoverable: bool = True
    status: str = "error"


@dataclass(slots=True, frozen=True)
class BackendStatus(Payload):
    """Orchestration-layer readiness."""

    status: str
    message: str = ""
    units: dict[str, dict[str, str]] = field(default_factory=dict)


@dataclass(slots=True, frozen=True)
class SecretStatus(Payload):
    """Whether a named secret is set. The raw value is never included."""

    secret_name: str
    is_set: bool
    masked: str | None = None


@dataclass(slots=True, frozen=True)
class SessionStatus(Payload):
    """Session lifecycle indicator (`created`, `stopped`)."""

    status: str


@dataclass(slots=True, frozen=True)
class SessionUpdated(Payload):
    """Backend-owned session metadata changed (title, profile, usage snapshot)."""

    title: str
    title_source: str = "backend"
    agent_category: str | None = None
    instruction_names: tuple[str, ...] = ()
    session_metadata: dict[str, Any] | None = None
    model: str | None = None


@dataclass(slots=True, frozen=True)
class RunStatus(Payload):
    """Run lifecycle indicator (`running`, `waiting`, `interrupted`, `completed`)."""

    status: str
    agent_id: str = ""


@dataclass(slots=True, frozen=True)
class AgentInference(Payload):
    """One agent reasoning pass around the model call."""

    phase: str
    outcome: str | None = None
    agent_id: str = ""


@dataclass(slots=True, frozen=True)
class ToolCallRequested(Payload):
    """The model asked for a tool call."""

    tool_call_id: str
    tool_name: str
    arguments: dict[str, Any] = field(default_factory=dict)
    requires_confirmation: bool = False
    agent_message: str | None = None
    confirmation_options: tuple[str, ...] = ()
    agent_id: str = ""


@dataclass(slots=True, frozen=True)
class ToolStarted(Payload):
    """Tool execution began."""

    tool_call_id: str
    tool_name: str
    stream_id: str | None = None
    agent_id: str = ""


@dataclass(slots=True, frozen=True)
class ToolCompleted(Payload):
    """Tool execution finished."""

    tool_call_id: str
    tool_name: str
    return_code: int | None = None
    stream_id: str | None = None
    agent_id: str = ""


@dataclass(slots=True, frozen=True)
class ToolFailed(Payload):
    """Tool execution failed."""

    tool_call_id: str
    tool_name: str
    error: str
    stream_id: str | None = None
    agent_id: str = ""


@dataclass(slots=True, frozen=True)
class SubagentStarted(Payload):
    """A delegated agent began inside the parent session."""

    subagent_type: str
    subagent_agent_id: str
    parent_run_id: str
    parent_tool_call_id: str
    task_name: str | None = None
    task: str | None = None


@dataclass(slots=True, frozen=True)
class SubagentCompleted(Payload):
    """A delegated subagent run finished."""

    subagent_type: str
    subagent_agent_id: str
    parent_run_id: str
    parent_tool_call_id: str
    tool_calls: int = 0
    reference_count: int = 0
    confidence: float = 0.0


@dataclass(slots=True, frozen=True)
class SubagentFailed(Payload):
    """A delegated subagent run failed."""

    subagent_type: str
    subagent_agent_id: str
    parent_run_id: str
    parent_tool_call_id: str
    error: str


# -- Outbound info payloads ---------------------------------------------------


@dataclass(slots=True, frozen=True)
class SessionCatalog(Payload):
    """Newest-first summaries of the durable sessions available to resume."""

    sessions: tuple[dict[str, Any], ...] = ()


@dataclass(slots=True, frozen=True)
class SessionResumed(Payload):
    """The durable state needed for a frontend to resume one conversation."""

    title: str
    status: str
    updated_at: str
    main_agent_id: str = ""
    agents: dict[str, dict[str, Any]] = field(default_factory=dict)
    session_config: dict[str, Any] = field(default_factory=dict)
    session_metadata: dict[str, Any] = field(default_factory=dict)
    command_tool_calls: tuple[dict[str, Any], ...] = ()
    messages: tuple[dict[str, str], ...] = ()
    runs: tuple[dict[str, Any], ...] = ()


@dataclass(slots=True, frozen=True)
class RunResponse(Payload):
    """The assistant's answer for the turn — the content the user reads."""

    content: str
    mode: str = "final"


# -- Stream plane -------------------------------------------------------------


@dataclass(slots=True, frozen=True)
class StreamChunk(Payload):
    """One tool stdout/stderr chunk — the highest-volume payload.

    Correlation (`request_id`/`session_id`/`run_id`) lives on the envelope, so no
    per-chunk headers dict is built. In-process, chunk order is preserved by the
    single-consumer output queue; a wire bridge would re-add a `seq` header (§7).
    """

    stream_id: str
    tool_call_id: str
    channel: str
    content: str
    agent_id: str = ""


# -- The envelope -------------------------------------------------------------


@dataclass(slots=True, frozen=True)
class Event:
    """One item on the `EventBus`: a typed contract event with correlation."""

    type: EventType
    source: Source
    payload: Payload = Empty()
    request_id: str | None = None
    session_id: str | None = None
    run_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """Return a minimal serializable view for tracing, `--raw`, or a wire bridge.

        Only the in-process contract fields are emitted. A wire bridge is what adds
        the wire-only fields at the boundary: `schema_version` / `id` / `timestamp` /
        `direction`, plus a `seq` for stream-chunk ordering (see §7).
        """

        payload: dict[str, Any] = {
            "type": self.type.value,
            "source": self.source.value,
            "data": payload_to_dict(self.payload),
        }
        if self.request_id is not None:
            payload["request_id"] = self.request_id
        if self.session_id is not None:
            payload["session_id"] = self.session_id
        if self.run_id is not None:
            payload["run_id"] = self.run_id
        return payload


def payload_to_dict(payload: Payload) -> dict[str, Any]:
    """Return a shallow dict view of one payload's fields (display/serialization)."""

    if not is_dataclass(payload):
        return {}
    return {
        item.name: getattr(payload, item.name)
        for item in dataclass_fields(payload)
        if getattr(payload, item.name) is not None
    }
