"""Typed payloads carried by addressed frontend workflow packages.

The universal envelope is `PortPackage`, and each receiving endpoint owns the
closed `PortDataType` enum that selects its handler. This module owns the typed,
frozen payload dataclasses plus `Source` and the helper that places workflow
correlation inside a package's `data` object.

Message families (by role):

- ``request.*`` — inbound: a party asks the orchestrator to act.
- ``signal.*``  — outbound workflow-activity indicators: handshakes, status/lifecycle
  enums, and progress. A signal indicates *what the workflow is doing*.
- ``info.*``    — outbound content carriers: the actual message the client consumes
  as the result (today ``info.run.response``).
- ``stream.chunk`` — outbound streamed tool stdout/stderr.

Payloads are `slots=True, frozen=True`: no per-instance ``__dict__``, cheap to
allocate, hashable, and safe to share across the dispatch loop, run workers, and tool
executors without copying. There is no second frontend event envelope.
"""

from __future__ import annotations

from dataclasses import dataclass, field, fields as dataclass_fields, is_dataclass
from enum import Enum
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from aiix.orchestration.ports import PortPackage


class Source(Enum):
    """Which module produced a workflow package."""

    FRONTEND = "frontend"
    AGENT_RUNTIME = "agent_runtime"
    ORCHESTRATOR = "orchestrator"
    SUBAGENT = "subagent"


class Payload:
    """Marker base; every concrete payload is a frozen, slotted dataclass."""

    __slots__ = ()


# -- Inbound request payloads -------------------------------------------------


@dataclass(slots=True, frozen=True)
class Empty(Payload):
    """Payload for packages whose correlation metadata carries everything."""


def build_workflow_package(
    data_type: Enum,
    payload: Payload | None = None,
    *,
    source: Source,
    signature: str | None = None,
    session_id: str | None = None,
    final: bool | None = None,
) -> "PortPackage":
    """Build a frontend workflow message in the universal port-package envelope."""

    from aiix.orchestration.ports import build_package

    data: dict[str, Any] = {
        "payload": payload if payload is not None else Empty(),
        "source": source,
    }
    if signature is not None:
        data["signature"] = signature
    if session_id is not None:
        data["session_id"] = session_id
    if final is not None:
        data["final"] = final
    return build_package(data_type, **data)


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
    # Unfinished shell jobs an earlier AIIX run left behind, found in the monitor
    # list. The frontend asks the user to recover or discard them.
    pending_job_recovery: int = 0


@dataclass(slots=True, frozen=True)
class InterfaceAttached(Payload):
    """The identity this frontend is addressed by from now on.

    There is no matching inbound request. Attaching is a direct call on the
    Orchestrator carrying the frontend's receive channel, because creating a conduit
    cannot travel over the conduit it creates. This is the announcement that follows,
    sent through the new port so delivering it proves the port works. A frontend
    still cannot name its own identity: the Orchestrator assigns it, exactly as it
    does for a runtime.
    """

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
    """Answer a confirmation-required tool call with an optional reject reason."""

    signature: str
    decision: str
    rejection_reason: str | None = None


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
class TempCleanupRequest(Payload):
    """Request deletion of every eligible inactive temp artifact."""

    confirmed: bool = False


@dataclass(slots=True, frozen=True)
class TempStorageStatus(Payload):
    """Report bounded temp usage without exposing artifact contents."""

    total_bytes: int
    reclaimable_bytes: int
    limit_bytes: int | None
    cleanup_confirmation_required: bool
    reclaimed_bytes: int = 0
    deleted_artifacts: int = 0


@dataclass(slots=True, frozen=True)
class ShellJobRecovery(Payload):
    """The user's answer about unfinished jobs from an earlier AIIX run.

    `recover` reattaches or settles them; `discard` stops and deletes them.
    """

    decision: str


@dataclass(slots=True, frozen=True)
class ShellJobRecoveryStatus(Payload):
    """What one recovery decision did, as counts."""

    decision: str
    reattached: int = 0
    finished: int = 0
    lost: int = 0
    discarded: int = 0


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
class SecretStatus(Payload):
    """Whether a named secret is set. The raw value is never included."""

    secret_name: str
    is_set: bool
    masked: str | None = None


@dataclass(slots=True, frozen=True)
class SessionStatus(Payload):
    """Session lifecycle indicator (`created`, `stopped`).

    `engine` names the engine that runs the session's turns. It is set on
    `created`: the engine is fixed at creation, so a frontend can choose its
    presentation once per session.
    """

    status: str
    engine: str = ""


@dataclass(slots=True, frozen=True)
class SessionUpdated(Payload):
    """Backend-owned session metadata changed (title, area, usage snapshot)."""

    title: str
    title_source: str = "backend"
    agent_area: str | None = None
    session_metadata: dict[str, Any] | None = None
    model: str | None = None


@dataclass(slots=True, frozen=True)
class RunStatus(Payload):
    """Run lifecycle indicator (`running`, `waiting`, `interrupted`, `completed`)."""

    status: str
    runtime_id: str = ""


@dataclass(slots=True, frozen=True)
class AgentInference(Payload):
    """One agent reasoning pass around the model call.

    On `done`, `context_tokens` is the prompt size the provider reported for this
    call (the realized context, after adapter translation) and `context_window` is
    the model's limit when the catalog knows it.
    """

    phase: str
    outcome: str | None = None
    runtime_id: str = ""
    context_tokens: int | None = None
    context_window: int | None = None


@dataclass(slots=True, frozen=True)
class MemoryIntegration(Payload):
    """Subagent lessons being filed into memory before the main agent responds.

    `status` is `started`, `completed`, or `timed_out` (filing carries on in the
    background). `lessons` counts the lessons being filed; `stored` counts the
    memory items written, known only once `completed`.
    """

    status: str
    lessons: int = 0
    stored: int = 0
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
class TaskFlowNode(Payload):
    """One named task and its current module-owned execution status."""

    node_id: str
    name: str
    status: str


@dataclass(slots=True, frozen=True)
class TaskFlowUpdated(Payload):
    """A complete sequential task-flow snapshot for live frontend replacement."""

    flow_id: str
    name: str
    status: str
    revision: int
    nodes: tuple[TaskFlowNode, ...]
    module_id: str


@dataclass(slots=True, frozen=True)
class TopicUpdated(Payload):
    """A snapshot of one session's topic frame, for live frontend replacement.

    Sent only for sessions running the topic context engine. It is a projection of
    durable state, not a claim about a transition: a frontend that misses one
    snapshot is corrected by the next, and a frontend that ignores the type
    entirely loses nothing but a breadcrumb.
    """

    active_topic_id: str
    title: str
    completion: str
    folded_count: int
    archived_count: int
    last_action: str = ""
    folded_titles: tuple[str, ...] = ()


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
class ShellJobStarted(Payload):
    """A detached shell command was admitted under its tool-call signature."""

    signature: str


@dataclass(slots=True, frozen=True)
class ShellJobCompleted(Payload):
    """A detached signature-keyed shell job reached a terminal state."""

    signature: str
    status: str


@dataclass(slots=True, frozen=True)
class SubagentStarted(Payload):
    """A delegated agent began inside the parent session."""

    subagent_area: str
    subagent_runtime_id: str
    parent_signature: str
    parent_tool_signature: str
    task_name: str | None = None
    task: str | None = None


@dataclass(slots=True, frozen=True)
class SubagentCompleted(Payload):
    """A delegated subagent run finished."""

    subagent_area: str
    subagent_runtime_id: str
    parent_signature: str
    parent_tool_signature: str
    tool_calls: int = 0
    reference_count: int = 0
    confidence: float = 0.0


@dataclass(slots=True, frozen=True)
class SubagentYielded(Payload):
    """A delegated subagent explicitly handed control back to its parent."""

    subagent_area: str
    subagent_runtime_id: str
    parent_signature: str
    parent_tool_signature: str
    summary: str
    handoff_job_signatures: tuple[str, ...] = ()
    tool_calls: int = 0


@dataclass(slots=True, frozen=True)
class SubagentIterationLimit(Payload):
    """A delegated subagent stopped at its iteration limit.

    It looked stuck (`looks_stuck`), or more budget was not granted. Not a
    failure: the parent main agent takes the work over.
    """

    subagent_area: str
    subagent_runtime_id: str
    parent_signature: str
    parent_tool_signature: str
    summary: str = ""
    looks_stuck: bool = False
    tool_calls: int = 0


@dataclass(slots=True, frozen=True)
class SubagentFailed(Payload):
    """A delegated subagent run failed."""

    subagent_area: str
    subagent_runtime_id: str
    parent_signature: str
    parent_tool_signature: str
    error: str


@dataclass(slots=True, frozen=True)
class RuntimeState:
    """Typed frontend projection of one live snapshot or durable record.

    `status` is the orchestrator's summary status: a live runtime's own
    `idle`/`active`/`error`, or, once it is `lost`, why it ended when that is known
    (`terminated`, `finished`) and `lost` otherwise.
    """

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
class ModuleState:
    """One loaded feature module in the orchestrator status summary."""

    module_id: str
    status: str  # `idle` or `error`
    message: str = ""


@dataclass(slots=True, frozen=True)
class SchedulerState:
    """Admission counters from the runtime scheduler."""

    active_runtimes: int = 0
    active_operations: int = 0
    active_shell_jobs: int = 0
    waiting_admissions: int = 0


@dataclass(slots=True, frozen=True)
class OrchestratorStatus(Payload):
    """Summarize everything the orchestrator manages.

    `status` rolls the rest up: `error` when any live runtime or loaded module is in
    error, else `active` when any runtime is handling work, else `idle`. `workspace`
    is empty until `request.workspace.init` succeeds, and then so is everything else.
    """

    status: str
    workspace: str = ""
    runtimes: tuple[RuntimeState, ...] = ()
    modules: tuple[ModuleState, ...] = ()
    scheduler: SchedulerState = field(default_factory=SchedulerState)
    retention_errors: tuple[str, ...] = ()


@dataclass(slots=True, frozen=True)
class ProviderCost:
    """One provider's organization spend for the reported day.

    `status` is `ok` (with `amount_usd`), `missing_key` (no admin key is set), or
    `error` (the query failed; `message` says why and never holds a credential).
    """

    provider: str
    status: str
    amount_usd: float | None = None
    message: str = ""


@dataclass(slots=True, frozen=True)
class CostReport(Payload):
    """Organization spend per provider for one UTC day, from provider admin APIs.

    This is billed spend for the whole provider organization, not an estimate for
    this workspace; the per-session estimate lives in `conversation_status`.
    """

    date: str
    providers: tuple[ProviderCost, ...] = ()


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
    # The engine that runs this session's turns, fixed at creation.
    engine: str = ""


@dataclass(slots=True, frozen=True)
class RunResponse(Payload):
    """The assistant's answer for the turn — the content the user reads."""

    content: str
    mode: str = "final"


# -- Stream plane -------------------------------------------------------------


@dataclass(slots=True, frozen=True)
class StreamChunk(Payload):
    """One tool stdout/stderr chunk — the highest-volume payload.

    Correlation (`signature`/`session_id`) lives in package data, so no
    per-chunk headers dict is built. In-process, chunk order is preserved by the
    single-consumer output queue; a wire bridge would re-add a `seq` header (§7).
    """

    stream_id: str
    signature: str
    channel: str
    content: str
    runtime_id: str = ""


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
