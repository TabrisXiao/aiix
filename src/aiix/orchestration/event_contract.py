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
    RUNTIME_LIST = "request.runtime.list"
    RUNTIME_STATUS_REQUEST = "request.runtime.status"
    RUNTIME_CANCEL = "request.runtime.cancel"
    RUNTIME_INSTRUCTION = "request.runtime.instruction"
    RUNTIME_SUBSCRIBE = "request.runtime.subscribe"
    # The frontend asking to participate: it requests a port of its own and is given
    # an identity to be addressed by. Answered before the workspace exists, because a
    # frontend needs somewhere to receive replies before it can ask for anything else.
    INTERFACE_ATTACH = "request.interface.attach"
    # -- inbound (source: AGENT_RUNTIME) --
    TOOL_EXEC = "request.tool.exec"

    # -- outbound signals: handshake (exactly one first reply per request) --
    ACCEPTED = "signal.accepted"
    ERROR = "signal.error"
    # -- outbound signals: status / lifecycle / progress indicators --
    WORKSPACE_STATUS = "signal.workspace.status"
    BACKEND_STATUS = "signal.backend.status"
    SECRET_STATUS = "signal.secret.status"
    SESSION_STATUS = "signal.session.status"
    SESSION_UPDATED = "signal.session.updated"
    RUN_STATUS = "signal.run.status"
    AGENT_INFERENCE = "signal.agent.inference"
    AGENT_INSTRUCTION = "signal.agent.instruction"
    TOOL_CALL_REQUESTED = "signal.tool.call_requested"
    TOOL_STARTED = "signal.tool.started"
    TOOL_COMPLETED = "signal.tool.completed"
    TOOL_FAILED = "signal.tool.failed"
    SUBAGENT_STARTED = "signal.subagent.started"
    SUBAGENT_COMPLETED = "signal.subagent.completed"
    SUBAGENT_FAILED = "signal.subagent.failed"
    RUNTIME_CONTROL = "signal.runtime.control"
    RUNTIME_SUBSCRIPTION = "signal.runtime.subscription"
    RUNTIME_UPDATED = "signal.runtime.updated"

    # -- outbound info: content the client consumes as the result --
    SESSION_CATALOG = "info.session.catalog"
    SESSION_RESUMED = "info.session.resumed"
    RUN_RESPONSE = "info.run.response"
    INTERFACE_ATTACHED = "info.interface.attached"
    RUNTIME_CATALOG = "info.runtime.catalog"
    RUNTIME_STATUS = "info.runtime.status"
    AGENT_MESSAGE = "info.agent.message"

    # -- stream plane --
    STREAM_CHUNK = "stream.chunk"

    @property
    def closes_request(self) -> bool:
        """Return whether an event of this type ends the request it answers.

        The default answer for a type, used when an emitter does not state one. Most
        types are unambiguous: a result closes, progress does not. `RUNTIME_CONTROL`
        is the exception — it reports both `queued` and `applied` for one request — so
        its emitters say which they mean rather than relying on this.

        `signal.accepted` is deliberately *not* final: it is the handshake that opens
        a request, not an answer to it.
        """

        return self in _CLOSING_EVENT_TYPES

    @property
    def is_emergency(self) -> bool:
        """Return whether this type must ride the bus's emergency plane."""

        return self in {EventType.RUN_STOP, EventType.RUNTIME_CANCEL}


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
class InterfaceAttach(Payload):
    """Ask the orchestrator for a port of this frontend's own.

    Carries nothing: a frontend cannot name its own identity, because an identity it
    chose would be one it could also forge. The orchestrator assigns it, exactly as it
    does for a runtime.
    """


@dataclass(slots=True, frozen=True)
class InterfaceAttached(Payload):
    """The identity this frontend is addressed by from now on."""

    interface_id: str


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
    role: str = "user"
    origin: str = "user"
    info_id: str | None = None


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

    signature: str
    decision: str
    message: str | None = None


@dataclass(slots=True, frozen=True)
class RuntimeStatusRequest(Payload):
    """Request the current live or durable state of one session runtime."""

    runtime_id: str


@dataclass(slots=True, frozen=True)
class RuntimeCancelRequest(Payload):
    """Cancel current work or terminate one runtime through the runtime router."""

    runtime_id: str
    reason: str = "frontend requested runtime cancellation"
    terminate: bool = False


@dataclass(slots=True, frozen=True)
class RuntimeInstructionRequest(Payload):
    """Send one instruction to an active runtime's safe-checkpoint mailbox."""

    runtime_id: str
    content: str


@dataclass(slots=True, frozen=True)
class RuntimeSubscribeRequest(Payload):
    """Enable or disable lifecycle updates for one runtime or the whole session."""

    runtime_id: str | None = None
    enabled: bool = True


@dataclass(slots=True, frozen=True)
class ToolExec(Payload):
    """The runtime asking the orchestrator to execute one tool (inversion).

    `arguments` stays an open dict because each tool defines its own schema.
    """

    signature: str
    tool_name: str
    source_runtime_id: str
    arguments: dict[str, Any] = field(default_factory=dict)
    workspace: str = ""
    stream_id: str | None = None
    command_call_id: str | None = None


# -- Outbound signal payloads -------------------------------------------------


@dataclass(slots=True, frozen=True)
class Accepted(Payload):
    """The handshake for one request: whether it was taken up, and if not, why.

    `status` is `accepted` or `busy`. There is no separate busy *type*: refusing a
    request is one of the answers the handshake can give, not a different kind of
    event, and modelling it as a type meant every consumer had to learn two shapes for
    one thing. A `busy` handshake is final — nothing further follows it.

    `active_signature` names the run already in progress, when there is one.
    """

    request_type: str
    summary: str = "Request accepted."
    status: str = "accepted"
    active_signature: str | None = None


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
    runtime_id: str = ""


@dataclass(slots=True, frozen=True)
class AgentInference(Payload):
    """One agent reasoning pass around the model call."""

    phase: str
    outcome: str | None = None
    runtime_id: str = ""


@dataclass(slots=True, frozen=True)
class AgentMessage(Payload):
    """Assistant content emitted before its associated tool calls begin."""

    info_id: str
    content: str
    runtime_id: str = ""


@dataclass(slots=True, frozen=True)
class AgentInstruction(Payload):
    """A concurrent user instruction was queued, applied, or rejected."""

    status: str
    runtime_id: str


@dataclass(slots=True, frozen=True)
class ToolCallRequested(Payload):
    """The model asked for a tool call."""

    signature: str
    tool_name: str
    arguments: dict[str, Any] = field(default_factory=dict)
    requires_confirmation: bool = False
    confirmation_options: tuple[str, ...] = ()
    runtime_id: str = ""


@dataclass(slots=True, frozen=True)
class ToolStarted(Payload):
    """Tool execution began."""

    signature: str
    tool_name: str
    stream_id: str | None = None
    runtime_id: str = ""


@dataclass(slots=True, frozen=True)
class ToolCompleted(Payload):
    """Tool execution finished."""

    signature: str
    tool_name: str
    return_code: int | None = None
    result_status: str | None = None
    stream_id: str | None = None
    runtime_id: str = ""


@dataclass(slots=True, frozen=True)
class ToolFailed(Payload):
    """Tool execution failed."""

    signature: str
    tool_name: str
    error: str
    stream_id: str | None = None
    runtime_id: str = ""


@dataclass(slots=True, frozen=True)
class SubagentStarted(Payload):
    """A delegated agent began inside the parent session."""

    subagent_type: str
    subagent_runtime_id: str
    parent_turn_signature: str
    parent_tool_signature: str
    task_name: str | None = None
    task: str | None = None


@dataclass(slots=True, frozen=True)
class SubagentCompleted(Payload):
    """A delegated subagent run finished."""

    subagent_type: str
    subagent_runtime_id: str
    parent_turn_signature: str
    parent_tool_signature: str
    tool_calls: int = 0
    reference_count: int = 0
    confidence: float = 0.0


@dataclass(slots=True, frozen=True)
class SubagentFailed(Payload):
    """A delegated subagent run failed."""

    subagent_type: str
    subagent_runtime_id: str
    parent_turn_signature: str
    parent_tool_signature: str
    error: str


@dataclass(slots=True, frozen=True)
class RuntimeState:
    """Typed frontend projection of one live snapshot or durable record."""

    runtime_id: str
    runtime_kind: str
    session_id: str
    parent_runtime_id: str | None
    signature: str | None
    status: str
    created_at: str
    updated_at: str
    worker_alive: bool | None = None
    active_operations: int = 0
    pending_instructions: int = 0
    pending_requests: int = 0


@dataclass(slots=True, frozen=True)
class RuntimeControl(Payload):
    """Confirm one frontend runtime control after the internal router accepts it."""

    action: str
    runtime_id: str
    status: str
    accepted: bool = True
    message: str = ""


@dataclass(slots=True, frozen=True)
class RuntimeSubscription(Payload):
    """Confirm an opt-in runtime lifecycle subscription change."""

    runtime_id: str | None
    enabled: bool


@dataclass(slots=True, frozen=True)
class RuntimeUpdated(Payload):
    """Project an observed lifecycle update for a subscribed runtime."""

    runtime: RuntimeState


# -- Outbound info payloads ---------------------------------------------------


@dataclass(slots=True, frozen=True)
class SessionCatalog(Payload):
    """Newest-first summaries of the durable sessions available to resume."""

    sessions: tuple[dict[str, Any], ...] = ()


@dataclass(slots=True, frozen=True)
class RuntimeCatalog(Payload):
    """Return the complete durable/live runtime tree for one session."""

    runtimes: tuple[RuntimeState, ...] = ()


@dataclass(slots=True, frozen=True)
class RuntimeStatus(Payload):
    """Return one live or durable runtime state."""

    runtime: RuntimeState


@dataclass(slots=True, frozen=True)
class SessionResumed(Payload):
    """The durable state needed for a frontend to resume one conversation."""

    title: str
    status: str
    updated_at: str
    main_runtime_id: str = ""
    agents: dict[str, dict[str, Any]] = field(default_factory=dict)
    session_config: dict[str, Any] = field(default_factory=dict)
    session_metadata: dict[str, Any] = field(default_factory=dict)
    command_tool_calls: tuple[dict[str, Any], ...] = ()
    messages: tuple[dict[str, str], ...] = ()


@dataclass(slots=True, frozen=True)
class RunResponse(Payload):
    """The assistant's answer for the turn — the content the user reads."""

    content: str
    mode: str = "final"


# -- Stream plane -------------------------------------------------------------


@dataclass(slots=True, frozen=True)
class StreamChunk(Payload):
    """One tool stdout/stderr chunk — the highest-volume payload.

    Correlation (`request_id`/`session_id`/`turn_signature`) lives on the envelope, so no
    per-chunk headers dict is built. In-process, chunk order is preserved by the
    single-consumer output queue; a wire bridge would re-add a `seq` header (§7).
    """

    stream_id: str
    signature: str
    channel: str
    content: str
    runtime_id: str = ""


# The outbound types that end the request they answer. Everything not listed is
# progress: it tells the requester where its work stands and leaves the request open.
_CLOSING_EVENT_TYPES = frozenset(
    {
        # Refusals and failures end a request as surely as a result does.
        EventType.ERROR,
        # Results.
        EventType.WORKSPACE_STATUS,
        EventType.BACKEND_STATUS,
        EventType.SECRET_STATUS,
        EventType.SESSION_STATUS,
        EventType.SESSION_CATALOG,
        EventType.SESSION_RESUMED,
        EventType.RUN_RESPONSE,
        EventType.INTERFACE_ATTACHED,
        EventType.RUNTIME_CATALOG,
        EventType.RUNTIME_STATUS,
        EventType.RUNTIME_SUBSCRIPTION,
    }
)


# -- The envelope -------------------------------------------------------------


@dataclass(slots=True, frozen=True)
class Event:
    """One item on the `EventBus`: a typed contract event with correlation."""

    type: EventType
    source: Source
    payload: Payload = Empty()
    request_id: str | None = None
    session_id: str | None = None
    turn_signature: str | None = None
    # Whether this outbound event closes the request it answers (`G10`). Progress is
    # non-final; a result is final. Consumers ask this instead of memorising which
    # types happen to be terminal — a list that is wrong the moment one is added.
    # `None` on inbound events, which close nothing.
    final: bool | None = None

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
        if self.final is not None:
            payload["final"] = self.final
        if self.turn_signature is not None:
            payload["turn_signature"] = self.turn_signature
        return payload


def payload_to_dict(payload: Payload) -> dict[str, Any]:
    """Return a recursively serializable view of one typed payload."""

    if not is_dataclass(payload):
        return {}
    return {
        item.name: _payload_value(getattr(payload, item.name))
        for item in dataclass_fields(payload)
        if getattr(payload, item.name) is not None
    }


def _payload_value(value: Any) -> Any:
    """Serialize nested typed value objects without weakening the bus contract."""

    if is_dataclass(value):
        return {
            item.name: _payload_value(getattr(value, item.name))
            for item in dataclass_fields(value)
            if getattr(value, item.name) is not None
        }
    if isinstance(value, tuple):
        return tuple(_payload_value(item) for item in value)
    if isinstance(value, list):
        return [_payload_value(item) for item in value]
    if isinstance(value, dict):
        return {key: _payload_value(item) for key, item in value.items()}
    return value
