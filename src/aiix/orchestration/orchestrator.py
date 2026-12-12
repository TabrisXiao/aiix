"""The always-on orchestration layer for aiix.

The orchestrator is the communication center between a frontend and the agent
runtime. It reads every inbound `PortPackage` from one `EventBus` (emergency plane
first, then input) and sends every reply to each attached frontend's own port. It hosts
the session, memory, and secret services and owns turn concurrency,
interruption, and tool execution.

Concurrency model
-----------------
- **One dispatch loop.** `run_forever` reads packages sequentially and returns each to
  a handler quickly. Fast requests are serviced inline; long operations are handed
  to session-lifetime runtime wrappers owned by the runtime registry.
- **One active agent turn per session.** A second `RUN_MESSAGE` becomes an ordered
  instruction for the active Agent Runtime and is applied at a safe checkpoint.
- **Full tool inversion.** An Agent Runtime emits a signed `TOOL_EXEC` request and
  waits for its transient response. The dispatch loop routes the request to the
  session's persistent Shell Execution Runtime, whose wrapper owns operation workers,
  cancellation, supervision, and concurrency admission.
- **Emergency stop.** `RUN_STOP` arrives on the emergency plane and is serviced ahead
  of queued input. It cancels the run's `CancellationToken`, which both unwinds the
  run loop at its next checkpoint and lets a live shell subprocess's watchdog kill it.
"""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable
from urllib.parse import urlsplit

from aiix.config.agent_areas import AgentArea
from aiix.modules.contracts import ShellGuardContext
from aiix.config.session_config import SessionConfigurationError
from aiix.domain.models import (
    PER_REQUEST_RUNTIME_KINDS,
    SESSION_HOST_RUNTIME_KINDS,
    RuntimeRecord,
    runtime_summary_status,
)
from aiix.domain.protocol import new_message_id
from aiix.orchestration.event_bus import EventBus
from aiix.orchestration.event_contract import (
    Accepted,
    AgentInstruction,
    CostReport,
    Error,
    InterfaceAttached,
    ModuleState,
    OrchestratorStatus,
    ProviderCost,
    RunMessage,
    RunResponse,
    RuntimeCancelRequest,
    RuntimeCatalog,
    RuntimeControl,
    RuntimeInstructionRequest,
    RuntimeState,
    RuntimeStatus as RuntimeStatusPayload,
    RuntimeStatusRequest,
    RuntimeSubscribeRequest,
    RuntimeSubscription,
    RuntimeUpdated,
    SchedulerState,
    SecretStatus,
    ShellJobCompleted,
    SessionCatalog,
    SessionConfigUpdate,
    SessionResume,
    SessionResumed,
    SessionStatus,
    SessionUpdated,
    Source,
    ToolExec,
    ToolConfirm,
    ShellJobRecovery,
    ShellJobRecoveryStatus,
    TempCleanupRequest,
    TempStorageStatus,
    WorkspaceStatus,
    build_workflow_package,
)
from aiix.orchestration.event_sink import GatewayEventSink
from aiix.orchestration.turn_helpers import (
    _main_agent,
    _session_updated_payload,
    _should_run_initial_triage,
)
from aiix.orchestration.activity_recorder import ActivityRecorder
from aiix.orchestration.ports import (
    PORT_ACCEPTED,
    PORT_INVALID_TARGET,
    PORT_REJECTED,
    PORT_UNKNOWN_DATA,
    ORCHESTRATOR_TARGET,
    InterfaceEndpoint,
    OrchestratorEndpoint,
    OrchestratorIO,
    PortPackage,
    RuntimeConduit,
    build_package,
    read_package,
)
from aiix.orchestration.workspace import (
    Workspace,
    WorkspaceError,
    initialize_workspace,
    load_core_config,
)
from aiix.runtime.runtime_modules import (
    AgentRuntimeModule,
    AgentTurnPayload,
    InternetAccessPayload,
    InternetAccessRuntime,
    MemoryPayload,
    MemoryRuntime,
    ShellExecutionRuntime,
    ShellExecutionPayload,
    SubagentRuntimeModule,
)
from aiix.runtime.agent import AgentRuntime, ToolApprovalDecision
from aiix.runtime.agent_update import AgentUpdateType
from aiix.runtime.runtime_object import (
    RuntimeInstruction,
    RuntimeObject,
    RuntimeOperationContext,
    RuntimeOperationKey,
    RuntimeSnapshot,
)
from aiix.runtime.runtime_registry import RuntimeRegistry
from aiix.runtime.runtime_completion import BackgroundResult
from aiix.runtime.runtime_request import (
    TERMINAL_REQUEST_STATUSES,
    RequestResponse,
    RequestStage,
)
from aiix.runtime.runtime_scheduler import RuntimeResourceClaim
from aiix.runtime.runtime_router import (
    RuntimeCancel,
    RuntimeEmpty,
    RuntimeMessage,
    RuntimeMessageType,
    RuntimeResult,
    RuntimeRouter,
)
from aiix.runtime.internet_access import INTERNET_TOOL_GROUP
from aiix.runtime.shell_tool import SHELL_TOOL_NAME
from aiix.runtime.tool_gateway import ToolExecRequest
from aiix.runtime.tool_registry import ToolExecutionContext, ToolRegistry, ToolResult
from aiix.security.secret_store import DEFAULT_SECRET_NAME, load_secret_from_environment
from aiix.unit import AiixUnit

if TYPE_CHECKING:
    from aiix.bootstrap import ApplicationContext

InboundDataType = OrchestratorEndpoint.PortDataType
FrontendDataType = InterfaceEndpoint.PortDataType

# Memory operations are short: registration only queues a note, and a search makes
# at most one model call over a small queue.
MEMORY_MAX_OPERATIONS = 4
# How long shutdown waits for the ending session's conversation record, which may
# need one summarizer call. Shutdown proceeds when it runs out.
MEMORY_SHUTDOWN_GRACE_SECONDS = 15.0


def _describe(value: Any) -> Any:
    """Return a JSON-safe view of one package payload.

    Package data is not guaranteed serialisable — the shell execution runtime module's
    `PortDataType.TOOL_EXEC` carries typed request records — and an observer must never fail
    on the traffic it is watching. Anything that can describe itself does; anything
    else degrades to its repr rather than taking the record down with it.
    """

    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, dict):
        return {str(key): _describe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_describe(item) for item in value]
    to_dict = getattr(value, "to_dict", None)
    if callable(to_dict):
        try:
            return _describe(to_dict())
        except Exception:  # noqa: BLE001
            pass
    return repr(value)


class RuntimeToolGateway:
    """Route signed tool requests to their definition-owned runtime through a port.

    The runtime calls `execute`; this gateway sends a
    `ShellExecutionRuntime.PortDataType.TOOL_EXEC` package to the shared runtime the
    orchestrator supplies, then waits on the source RuntimeObject's
    transient request controller. The orchestrator only routes the response; no
    global pending response registry exists.
    """

    def __init__(
        self,
        bus: EventBus,
        resolve_runtime: Callable[[str], RuntimeObject | None],
    ) -> None:
        """Store the bus and the active-runtime resolver.

        No routing lives here. The calling runtime supplies the conduit it was handed,
        so this gateway cannot address anything the caller was not already given.
        """

        self._bus = bus
        self._resolve_runtime = resolve_runtime

    def execute(
        self,
        exec_request: ToolExecRequest,
        *,
        conduit: "RuntimeConduit | None",
        event_sink: object,
        session_config: dict[str, object] | None,
        cancellation: object,
    ) -> ToolResult:
        """Ask the orchestrator to run one tool and block for its result."""

        source_runtime_id = exec_request.source_runtime_id
        source_runtime = self._resolve_runtime(source_runtime_id)
        if source_runtime is None:
            raise RuntimeError(f"Requesting runtime is unavailable: {source_runtime_id}")
        signature = exec_request.signature
        runtime_kind = exec_request.runtime_kind
        if runtime_kind == "shell_execution":
            data_type = ShellExecutionRuntime.PortDataType.TOOL_EXEC
        elif runtime_kind == "internet_access":
            data_type = InternetAccessRuntime.PortDataType.TOOL_EXEC
        elif runtime_kind.startswith("module.") and runtime_kind.endswith(".memory"):
            data_type = MemoryRuntime.PortDataType.TOOL_EXEC
        else:
            raise RuntimeError(f"Unsupported tool runtime kind: {runtime_kind}")
        request = build_package(
            data_type,
            payload=ToolExec(
                signature=signature,
                tool_name=exec_request.tool_name,
                arguments=exec_request.arguments,
                source_runtime_id=source_runtime_id,
                workspace=exec_request.workspace,
                stream_id=exec_request.stream_id,
            ),
            frontend_signature=exec_request.frontend_signature,
            session_id=exec_request.session_id,
            turn_signature=exec_request.turn_signature,
            source=Source.AGENT_RUNTIME,
            signature=signature,
        )
        try:
            # A runtime reaches another through a port, never the bus. `get_any_port`
            # names the capability rather than an instance, so the orchestrator decides
            # which shell execution runtime serves it — and creates one if none exists.
            # The conduit came from the caller's own operation context, bound to its
            # identity: `source_runtime_id` labels the request but does not route it.
            if conduit is None:
                raise RuntimeError(
                    f"Runtime holds no port conduit and cannot route: {source_runtime_id}"
                )
            port = conduit.get_any_port(runtime_kind)
            if port is None:
                raise RuntimeError(f"No {runtime_kind} runtime is available.")
            # Remember who this went to: a later change to the same request has to
            # reach the same runtime, and reports never carry a routing identifier.
            source_runtime.requests.mark_dispatched(signature, port.target_id)
            outcome = port.send(request)
            if outcome != PORT_ACCEPTED:
                raise RuntimeError(f"Tool request was not accepted: {outcome}")
            result = source_runtime.requests.await_response(signature)
            if not isinstance(result, ToolResult):
                raise RuntimeError("Tool runtime returned an invalid response.")
            return result
        except BaseException:
            request = source_runtime.requests.get(signature)
            if request.status not in {"succeeded", "failed", "cancelled"}:
                source_runtime.requests.cancel(signature)
            raise


class Orchestrator(AiixUnit):
    """Route contract events to services and the runtime through one `EventBus`."""

    def __init__(
        self,
        context_factory: Callable[[Workspace, dict], ApplicationContext],
        bus: EventBus,
    ) -> None:
        """Store the event bus and the factory that binds services to a workspace.

        The orchestrator starts **uninitialized**: its services do not exist until a
        `request.workspace.init` establishes the workspace (see §Workspace init).
        Every other request is rejected until then.
        """

        super().__init__()
        self._context_factory = context_factory
        self._bus = bus
        self._ctx: ApplicationContext | None = None
        self._exec_tools: ToolRegistry | None = None
        self._internet_tools: ToolRegistry | None = None
        self._memory_tools: ToolRegistry | None = None
        self._workspace: Workspace | None = None
        self._activity_recorder: "ActivityRecorder | None" = None
        self.io = OrchestratorIO(
            resolve=self._resolve_port_target,
            find_by_kind=self._find_runtime_by_kind,
            observe=self._observe_port_send,
            create_of_kind=self.create_runtime_of_kind,
        )
        self._runtime_registry: RuntimeRegistry | None = None
        # Frontends that completed the handshake, by the id they are addressed with.
        # Workspace-scoped, not session-scoped: a frontend outlives any one session.
        self._interfaces: dict[str, InterfaceEndpoint] = {}
        # The orchestrator's single tool runtime, shared by every session (`D7`).
        self._tool_runtime_id: str | None = None
        self._internet_runtime_id: str | None = None
        self._memory_runtime_id: str | None = None
        # Which interface each open request came in on, so its answers go back there
        # rather than to everyone. Entries are added when a request arrives through a
        # port and dropped when it closes or its interface detaches -- both, because a
        # request whose frontend leaves never closes.
        self._signature_origins: dict[str, str] = {}
        # The Orchestrator's own address, so inbound traffic is addressed rather than
        # written to a plane.
        self._self_endpoint = OrchestratorEndpoint(
            ORCHESTRATOR_TARGET,
            self._deliver_to_self,
        )
        # How each per-request runtime kind is minted. Registered during workspace
        # composition; empty until then, which is why a port to one is None before it.
        self._runtime_factories: dict[
            str, Callable[[str | None, str], "RuntimeObject | None"]
        ] = {}
        self._runtime_router: RuntimeRouter | None = None
        self._runtime_subscription_remove: Callable[[], None] | None = None
        self._runtime_watch_all: set[str] = set()
        self._runtime_watches: dict[str, set[str]] = {}
        self._stop_requested = False
        self._active_command_tool_calls: set[str] = set()
        self._lock = threading.Lock()
        # When `core.stream_activity` is on, every inbound event is echoed onto the
        # frontend's inbox so it can trace the workflow. Set at workspace init.
        self._stream_activity = False
        self.start()

    @property
    def workspace(self) -> Workspace | None:
        """Return the established workspace, or None before initialization."""

        return self._workspace

    @property
    def tool_runtime_id(self) -> str | None:
        """Return the shared tool runtime's id, or None before the workspace exists.

        There is exactly one, owned by the orchestrator rather than by any session
        (`D7`). Runtimes never need this — they resolve the capability by kind — but
        anything inspecting the system from outside does.
        """

        with self._lock:
            return self._tool_runtime_id

    @property
    def context(self) -> ApplicationContext | None:
        """Return the workspace-bound services, or None before initialization."""

        return self._ctx

    def list_core_tool_definitions(self, session_id: str) -> dict[str, object]:
        """Return every implemented tool available for direct core invocation."""

        if self._ctx is None or self._exec_tools is None:
            raise RuntimeError("The workspace is not initialized.")
        session = self._ctx.session_service.get_session(session_id)
        self._ctx.session_service.get_agent(session_id, session.main_runtime_id)
        return {
            "runtime_id": session.main_runtime_id,
            "tools": [
                {
                    "name": definition.name,
                    "description": definition.description,
                    "input_schema": dict(definition.input_schema),
                }
                for definition in self._exec_tools.list_definitions()
                if definition.direct_callable
            ],
        }

    def execute_direct_tool_call(
        self,
        session_id: str,
        tool_name: str,
        arguments: dict[str, object],
    ) -> dict[str, object]:
        """Execute and persist one interface-originated tool call.

        The wrapper writes session-level operational history but deliberately
        bypasses AgentRuntime, so the invoking agent gains no transcript turn.
        Tools remain free to perform their own documented side effects, including
        creating a nested agent through ``start_subagent``.
        """

        if self._ctx is None or self._exec_tools is None:
            raise RuntimeError("The workspace is not initialized.")
        session = self._ctx.session_service.get_session(session_id)
        agent = self._ctx.session_service.get_agent(
            session_id,
            session.main_runtime_id,
        )
        definitions = {
            definition.name: definition
            for definition in self._exec_tools.list_definitions()
            if definition.direct_callable
        }
        if tool_name not in definitions:
            raise KeyError(tool_name)

        with self._lock:
            if self.has_active_run(session_id):
                raise RuntimeError(
                    "Cannot call a core tool while an agent run is active."
                )
            if session_id in self._active_command_tool_calls:
                raise RuntimeError(
                    "Another direct tool call is already active for this session."
                )
            self._active_command_tool_calls.add(session_id)

        try:
            record = self._ctx.session_service.start_command_tool_call(
                session_id,
                runtime_id=agent.runtime_id,
                tool_name=tool_name,
                arguments=arguments,
            )
            source_runtime = self._session_runtime(session_id, "agent")
            signature = new_message_id("sig_tool")
            source_runtime.requests.plan(signature, record)
            tool_request = build_package(
                ShellExecutionRuntime.PortDataType.TOOL_EXEC,
                payload=ToolExec(
                    signature=signature,
                    tool_name=tool_name,
                    arguments=dict(arguments),
                    source_runtime_id=source_runtime.runtime_id,
                    workspace=agent.workspace,
                    command_call_id=record.command_call_id,
                ),
                frontend_signature=record.command_call_id,
                session_id=session_id,
                source=Source.FRONTEND,
                signature=signature,
            )
            try:
                # Same conduit the agent uses. Calling the handler directly would
                # bypass the inbox, so a runtime at capacity would refuse the request
                # with nothing holding it — and this caller would wait forever.
                # The agent runtime's own conduit, not one minted here: a frontend
                # tool call routes exactly as the agent's would.
                conduit = source_runtime.conduit
                if conduit is None:
                    raise RuntimeError(
                        "Runtime holds no port conduit and cannot route: "
                        f"{source_runtime.runtime_id}"
                    )
                port = conduit.get_any_port("shell_execution")
                if port is None:
                    raise RuntimeError("No shell execution runtime is available.")
                source_runtime.requests.mark_dispatched(signature, port.target_id)
                outcome = port.send(tool_request)
                if outcome != PORT_ACCEPTED:
                    raise RuntimeError(f"Tool request was not accepted: {outcome}")
                result = source_runtime.requests.await_response(signature)
                if not isinstance(result, ToolResult):
                    raise RuntimeError("Shell Execution Runtime returned an invalid response.")
            finally:
                request_state = source_runtime.requests.get(signature)
                if request_state.status not in TERMINAL_REQUEST_STATUSES:
                    source_runtime.requests.cancel(signature)
                source_runtime.requests.forget((signature,))
            spawned_runtime_ids: list[str] = []
            spawned_runtime_id = result.output.get("runtime_id")
            if (
                tool_name == "start_subagent"
                and isinstance(spawned_runtime_id, str)
                and spawned_runtime_id
            ):
                spawned_runtime_ids.append(spawned_runtime_id)
            completed = self._ctx.session_service.finish_command_tool_call(
                session_id,
                record.command_call_id,
                result=result.to_dict(),
                spawned_runtime_ids=spawned_runtime_ids,
            )
            if result.after_append is not None:
                result.after_append()
            return {
                "command_call_id": completed.command_call_id,
                "tool_name": completed.tool_name,
                "arguments": dict(completed.arguments),
                "result": dict(completed.result or {}),
                "session_recorded": True,
                "agent_transcript_recorded": False,
                "spawned_runtime_ids": list(completed.spawned_runtime_ids),
            }
        finally:
            with self._lock:
                self._active_command_tool_calls.discard(session_id)

    # -- Dispatch loop ----------------------------------------------------------

    def run_forever(self) -> None:
        """Read inbound events (emergency first) and dispatch until end-of-input."""

        try:
            while not self._stop_requested:
                event = self._bus.read_next(timeout=None)
                if event is None:
                    break
                self.handle(event)
        finally:
            self.stop()

    def _on_start(self) -> None:
        """Make the dispatch controller ready to serve requests."""

        self._bus.start()
        if self._ctx is not None:
            self._ctx.start()
        self._stop_requested = False

    def _on_stop(self) -> None:
        """Stop dispatch, active workers, and workspace-bound child units."""

        self._stop_requested = True
        self._bus.close_input()
        self.shutdown()
        self._bus.stop()

    def handle(self, package: PortPackage) -> None:
        """Dispatch one inbound package, converting failures into error signals.

        With `stream_activity` on, the event is first echoed back to the frontend
        (before dispatch, so the echo always precedes its own replies) — this is the
        activity trace a frontend renders. `WORKSPACE_INIT` is never echoed: the flag
        is only known after it is handled.
        """

        if self._stream_activity:
            self._publish(
                build_package(
                    FrontendDataType(package.data_type.value),
                    **dict(package.data),
                )
            )
        try:
            self._dispatch(package)
        except Exception as exc:  # noqa: BLE001
            self._reject(package, str(exc), code="REQUEST_FAILED")

    def shutdown(self) -> None:
        """Cancel in-flight runtime operations and join their workers."""

        self._cancel_pending_confirmations("Orchestrator is shutting down.")
        if self._ctx is not None:
            self._ctx.module_manager.memory_event("shutdown")
        if self._runtime_subscription_remove is not None:
            self._runtime_subscription_remove()
            self._runtime_subscription_remove = None
        if self._runtime_registry is not None:
            self._runtime_registry.stop_all("orchestrator is shutting down")
        if self._ctx is not None:
            self._ctx.stop()
        # Last: the recorder should observe the shutdown traffic above before its
        # writer stops and releases the file.
        if self._activity_recorder is not None:
            self._bus.set_recorder(None)
            self._activity_recorder.close()
            self._activity_recorder = None

    def _dispatch(self, package: PortPackage) -> None:
        """Route one package to its handler based on the receiver data type."""

        if package.data_type is InboundDataType.WORKSPACE_INIT:
            self._handle_workspace_init(package)
            return
        if package.data_type is InboundDataType.ORCHESTRATOR_STATUS_REQUEST:
            self._handle_orchestrator_status(package)
            return
        if package.data_type is InboundDataType.ORCHESTRATOR_TERMINATE:
            self._handle_orchestrator_terminate(package)
            return
        if self._ctx is None:
            self._reject(
                package,
                "The workspace is not initialized; send request.workspace.init first.",
                code="NOT_INITIALIZED",
            )
            return

        handlers = {
            InboundDataType.SESSION_CREATE: self._handle_session_create,
            InboundDataType.SESSION_LIST: self._handle_session_list,
            InboundDataType.SESSION_RESUME: self._handle_session_resume,
            InboundDataType.SESSION_CONFIG_UPDATE: self._handle_session_config_update,
            InboundDataType.RUN_MESSAGE: self._handle_run_message,
            InboundDataType.RUN_STOP: self._handle_run_stop,
            InboundDataType.RUN_COMPACT: self._handle_run_compact,
            InboundDataType.SESSION_STOP: self._handle_session_stop,
            InboundDataType.SECRET_SET: self._handle_secret_set,
            InboundDataType.SECRET_STATUS_REQUEST: self._handle_secret_status,
            InboundDataType.TOOL_CONFIRM: self._handle_tool_confirm,
            InboundDataType.RUNTIME_LIST: self._handle_runtime_list,
            InboundDataType.RUNTIME_STATUS_REQUEST: self._handle_runtime_status,
            InboundDataType.RUNTIME_CANCEL: self._handle_runtime_cancel,
            InboundDataType.RUNTIME_INSTRUCTION: self._handle_runtime_instruction,
            InboundDataType.RUNTIME_SUBSCRIBE: self._handle_runtime_subscribe,
            InboundDataType.TEMP_STATUS_REQUEST: self._handle_temp_status,
            InboundDataType.TEMP_CLEANUP: self._handle_temp_cleanup,
            InboundDataType.SHELL_JOBS_RECOVER: self._handle_shell_jobs_recover,
            InboundDataType.COST_TODAY: self._handle_cost_today,
        }
        handler = handlers.get(package.data_type)
        if handler is None:
            self._reject(
                package,
                f"Request type '{package.data_type.value}' is not implemented yet.",
                code="NOT_IMPLEMENTED",
            )
            return
        handler(package)

    def _handle_orchestrator_terminate(self, request: PortPackage) -> None:
        """Acknowledge frontend shutdown, then end dispatch and all runtimes."""

        self._reply(
            request,
            FrontendDataType.ACCEPTED,
            Accepted(
                request_type=request.data_type.value,
                summary="Orchestrator termination accepted.",
                status="terminating",
            ),
            final=True,
        )
        self._stop_requested = True
        self._bus.close_input()

    # -- Emit helpers -----------------------------------------------------------

    def _reply(
        self,
        request: PortPackage,
        data_type: InterfaceEndpoint.PortDataType,
        payload,
        session_id: str | None = None,
        final: bool | None = None,
    ) -> None:
        """Emit one outbound package correlated to the originating request.

        `final` says whether this closes the request. Left unset it comes from the
        type, which is right for everything whose answer does not depend on which
        reply it is — `RUNTIME_CONTROL` being the one that does.
        """

        self._publish(
            build_workflow_package(
                data_type,
                payload,
                source=Source.ORCHESTRATOR,
                signature=request.signature,
                session_id=session_id or request.session_id,
                final=data_type.closes_request if final is None else final,
            )
        )

    def _accept(
        self,
        request: PortPackage,
        summary: str,
        session_id: str | None = None,
        active_signature: str | None = None,
    ) -> None:
        """Emit the acceptance handshake for a valid request."""

        self._reply(
            request,
            FrontendDataType.ACCEPTED,
            Accepted(
                request_type=request.data_type.value,
                summary=summary,
                active_signature=active_signature,
            ),
            session_id,
        )

    def _reject(
        self,
        request: PortPackage,
        message: str,
        code: str = "INVALID_REQUEST",
    ) -> None:
        """Emit one recoverable error signal for a rejected request."""

        self._reply(
            request,
            FrontendDataType.ERROR,
            Error(
                request_type=request.data_type.value,
                code=code,
                message=message,
                recoverable=True,
            ),
        )

    # -- Workspace init ---------------------------------------------------------

    def _turn_executor(self):
        """Return the context's turn executor.

        Creating an agent runtime needs one, and the context owns it — which is what
        lets anything that can build a context also rehydrate session hosts, rather
        than only the Orchestrator.
        """

        executor = getattr(self._ctx, "agent_turn_executor", None)
        if executor is None:
            raise RuntimeError(
                "This application context cannot run agent turns: it was built "
                "without an outbound route."
            )
        return executor

    def _publish(self, package: PortPackage) -> None:
        """Send one outbound package to attached frontends through addressed ports.

        Frontend traffic takes the same route as runtime traffic, which is the point:
        one conduit means one place that sees everything, so the activity tap covers
        the edge as well as the middle.

        **A response goes to the port that asked, and only there** (`D3`). An event that
        answers a known request is addressed to the interface that sent it; anything
        else — a lifecycle projection, an event whose requester was a runtime — has no
        narrower set it could belong to, so it goes to every attached interface. There
        is no third case: `D7` settles that a port is never attached to a session, so
        "everyone in this session" is not a set that exists.

        With no interface attached there is nobody to address and the event is
        dropped. That is not a lost message: an unattached backend has no frontend to
        have told. Recording happens first, so developer mode still sees what a backend
        nobody is listening to would have said.
        """

        self._record_outbound(package)
        signature = package.signature
        with self._lock:
            origin = self._signature_origins.get(signature) if signature else None
            targets = [origin] if origin is not None else list(self._interfaces)
        for interface_id in targets:
            self.io.get_port(interface_id).send(package)
        # After delivery, never before: forgetting first would send the closing event
        # itself to everyone.
        if signature and package.final:
            self._forget_origin(signature)

    def _publish_to(self, interface_id: str, package: PortPackage) -> None:
        """Send one outbound package to a single frontend through its port.

        The addressed form of `_publish`, for the handshake reply that exists to be
        delivered on one specific port rather than broadcast to whoever is attached.
        """

        self._record_outbound(package)
        self.io.get_port(interface_id).send(package)

    def _record_outbound(self, package: PortPackage) -> None:
        """Offer an outbound package to the recorder without affecting delivery.

        The tap lives here rather than on the bus because this is now the only place
        outbound traffic passes: the bus carries inbound events alone, and a frontend
        receives on its own channel. An observer must never damage what it watches, so
        a recorder failure is swallowed.
        """

        recorder = self._activity_recorder
        if recorder is None:
            return
        try:
            recorder.record("out", package)
        except Exception:  # noqa: BLE001
            pass

    def _deliver_to_self(
        self,
        _target_id: str,
        package: dict,
        source_id: str = "",
    ) -> None:
        """Accept one workflow package addressed to the Orchestrator.

        The endpoint's receiver-owned data type is the dispatch selector itself. The
        admitted package is submitted unchanged to the priority bus after remembering
        the verified sending interface; there is no nested event to unwrap.
        """

        data_type, _data = read_package(package)
        if isinstance(data_type, InboundDataType):
            workflow_package = (
                package
                if isinstance(package, PortPackage)
                else PortPackage(package)
            )
            self._remember_origin(workflow_package, source_id)
            self._bus.submit(workflow_package)
            return
        raise NotImplementedError(
            "Orchestrator has no handler for port data type "
            f"'{getattr(data_type, 'value', '(untyped)')}'."
        )

    def _remember_origin(self, package: PortPackage, source_id: str) -> None:
        """Note which interface a request arrived on, so its answers can go back there.

        The identity comes from `Port`, which stamps it from the id it was bound to at
        hand-out time — not from the event, where a sender could have written anyone's.
        Only attached interfaces are recorded: a runtime's request has no frontend to
        answer to, and its events broadcast.
        """

        signature = package.signature
        if not signature or not source_id:
            return
        with self._lock:
            if source_id not in self._interfaces:
                return
            self._signature_origins[signature] = source_id

    def _forget_origin(self, signature: str) -> None:
        """Drop one workflow signature's origin once nothing can answer it.

        Without this the map grows for the life of the process, one entry per request
        ever sent. A closing event is the signal because it is the same signal the
        requester uses to stop waiting.
        """

        with self._lock:
            self._signature_origins.pop(signature, None)

    def attach_interface(
        self,
        deliver: Callable[[str, dict], None],
    ) -> str:
        """Register one frontend's receive channel and return the id to address it by.

        The handshake, and the one exchange that cannot itself be a request: creating
        a conduit cannot travel over the conduit it creates. A frontend has to be able
        to receive before it can be told anything, so it hands over `deliver` — where
        to reach it — and is given back the identity everything else addresses it by.
        This is the mirror of `ORCHESTRATOR_TARGET` being a fixed string rather than an
        assigned id: both ends of the first exchange need a name the other already has.

        From here on the frontend is a target like any other, which is what lets the
        whole system speak one protocol instead of keeping a separate event vocabulary
        for the edge. `info.interface.attached` is then sent *through* the new port, so
        the first thing a frontend receives on its own port is the id of that port —
        and delivering it is what proves the port works.

        Only the Orchestrator holds ports to interfaces. Runtimes do not address the
        frontend; the Orchestrator observes their traffic and broadcasts it here.
        """

        interface_id = new_message_id("interface")
        with self._lock:
            self._interfaces[interface_id] = InterfaceEndpoint(interface_id, deliver)
        self._publish_to(
            interface_id,
            build_workflow_package(
                FrontendDataType.INTERFACE_ATTACHED,
                InterfaceAttached(interface_id=interface_id),
                source=Source.ORCHESTRATOR,
                signature=new_message_id("sig"),
                final=True,
            ),
        )
        return interface_id

    def detach_interface(self, interface_id: str) -> bool:
        """Release one attached frontend. A port to it then reports `invalid`.

        Its open requests go with it. They are unanswerable — the port that asked is
        gone — and left behind they would pin an entry per request for the life of the
        process, each one addressing a target that can no longer be resolved.

        **Losing the last frontend rejects every pending tool confirmation.** That is
        the one place a departing port leaves a *runtime* stuck rather than merely
        leaking bookkeeping: a paused agent is waiting on a human decision, and with
        nobody attached no decision can ever arrive. Left alone it waits forever, which
        is the same unbounded wait an undeliverable response used to cause. A rejection
        is a bad answer; no answer is worse.

        While another frontend is still attached the confirmation stays pending, on
        purpose: it is addressed to whoever can answer it, not to whoever asked.

        Requests that were merely *correlated* to the departing port need no such
        rescue — nobody is blocked on them — so dropping the mapping is enough.
        """

        with self._lock:
            existed = self._interfaces.pop(interface_id, None) is not None
            if existed:
                self._signature_origins = {
                    signature: origin
                    for signature, origin in self._signature_origins.items()
                    if origin != interface_id
                }
            abandoned = existed and not self._interfaces
        if abandoned:
            self._cancel_pending_confirmations(
                "The frontend that could answer this confirmation disconnected."
            )
        return existed

    def _cancel_pending_confirmations(self, reason: str) -> None:
        """Reject every decision nobody can make any more.

        The durable interaction records are the index — there is no side table of
        waiters — so this walks them, finds the runtime each names, and cancels the
        open request that runtime is parked on. Cancelling is what `await_response`
        turns into a rejection.

        Best-effort throughout: a session that cannot be read, or a runtime already
        gone, is one with nobody left waiting.
        """

        if self._ctx is None or self._runtime_registry is None:
            return
        try:
            sessions = self._ctx.session_service.list_sessions()
        except Exception:  # noqa: BLE001
            return
        for session in sessions:
            pending = self._ctx.session_service.list_pending_tool_interactions(
                session.session_id
            )
            for signature, interaction in pending.items():
                runtime = self._runtime_registry.get(
                    str(interaction.get("runtime_id") or "")
                )
                if runtime is None:
                    continue
                try:
                    runtime.requests.cancel(
                        AgentRuntime.confirmation_signature(signature)
                    )
                except Exception:  # noqa: BLE001
                    continue
        _ = reason

    def _resolve_port_target(self, target_id: str) -> "RuntimeObject | None":
        """Resolve one port target. Only the Orchestrator may turn an ID into a target.

        Interfaces resolve here alongside runtimes, so `io.get_port` reaches either.
        A *runtime's* conduit reaches runtimes only: an interface has no record, and a
        runtime does not address the frontend directly — the Orchestrator observes
        runtime traffic and broadcasts it there.
        """

        if not target_id:
            return None
        if target_id == ORCHESTRATOR_TARGET:
            # Always reachable, and not in `_interfaces`: a frontend must be able to
            # name the Orchestrator before it has been told anything, which is the
            # opposite of an assigned interface id.
            return self._self_endpoint  # type: ignore[return-value]
        with self._lock:
            endpoint = self._interfaces.get(target_id)
        if endpoint is not None:
            return endpoint  # type: ignore[return-value]
        if self._runtime_registry is None:
            return None
        return self._runtime_registry.get(target_id)

    def _find_runtime_by_kind(
        self,
        runtime_kind: str,
        source_runtime_id: str,
    ) -> "RuntimeObject | None":
        """Return a runtime serving one kind: prefer idle, else any, else create.

        The session is derived from the *asking* runtime's own record, never from an
        argument: a caller that could name the session could reach into another one.

        The order is what makes this safe to call speculatively. Preferring an idle
        runtime spreads work rather than piling it on one; falling back to a busy one
        is still correct, because a runtime accepts into its inbox whether idle or
        busy; and creating only when the kind has no runtime at all is where "the
        Orchestrator creates a runtime because none can receive the request" (G6)
        applies. Asking does not mint — so acquiring a port has no side effect and
        nothing orphans when the caller changes its mind.

        A one-shot per-request kind is a poor fit for this door: callers should ask
        for creation explicitly and address the result by id.
        """

        if self._runtime_registry is None or not source_runtime_id:
            return None
        source = self._runtime_registry.get(source_runtime_id)
        if source is None:
            return None
        # The one kind that is not scoped at all: one per orchestrator, shared by every
        # session, so it resolves without the asker needing a session of its own.
        if runtime_kind == "shell_execution":
            try:
                return self._ensure_tool_runtime()
            except Exception:  # noqa: BLE001
                return None
        if runtime_kind == "internet_access":
            try:
                return self._ensure_internet_runtime()
            except Exception:  # noqa: BLE001
                return None
        if (self._ctx is not None and self._ctx.module_manager.memory
                and runtime_kind == self._ctx.module_manager.memory.runtime_kind
                and self._memory_tools is not None):
            try:
                return self._ensure_memory_runtime()
            except Exception:  # noqa: BLE001
                return None
        session_id = source.record.session_id
        if not session_id:
            return None
        if runtime_kind in SESSION_HOST_RUNTIME_KINDS:
            try:
                return self._session_runtime(session_id, "agent")
            except Exception:  # noqa: BLE001
                return None
        existing = [
            runtime
            for runtime in self._runtime_registry.list_session(session_id)
            if runtime.record.runtime_kind == runtime_kind
        ]
        for runtime in existing:
            try:
                if runtime.check_status().status == "idle":
                    return runtime
            except Exception:  # noqa: BLE001
                continue
        if existing:
            return existing[0]
        return self.create_runtime_of_kind(runtime_kind, source_runtime_id)

    def create_runtime_of_kind(
        self,
        runtime_kind: str,
        source_runtime_id: str,
    ) -> "RuntimeObject | None":
        """Create one runtime of a kind on behalf of the runtime that asked.

        The explicit door. A caller whose work needs a fresh runtime, currently a
        subagent delegation, takes the returned identity and addresses it by id.

        The session comes from the asking runtime's record — which may be `None`, and
        increasingly is: the tool runtime that creates most per-request work belongs to
        the orchestrator, not to a session (`D7`). Work that *is* session-scoped binds
        its session when its spec arrives, alongside its reporter (`reparent`), because
        both are properties of the work rather than of whoever executed the creation.
        """

        if self._runtime_registry is None or not source_runtime_id:
            return None
        source = self._runtime_registry.get(source_runtime_id)
        if source is None:
            return None
        factory = self._runtime_factories.get(runtime_kind)
        if factory is None:
            return None
        try:
            return factory(source.record.session_id, source_runtime_id)
        except Exception:  # noqa: BLE001
            return None

    def register_runtime_factory(
        self,
        runtime_kind: str,
        factory: "Callable[[str | None, str], RuntimeObject | None]",
    ) -> None:
        """Register how one per-request runtime kind is minted.

        Called during workspace composition, once per per-request kind. The factory
        receives the session and the runtime that asked, and returns a fresh runtime
        ready to be sent its work as a package.
        """

        from aiix.modules.manager import is_module_runtime_kind

        if (
            runtime_kind not in PER_REQUEST_RUNTIME_KINDS
            and not is_module_runtime_kind(runtime_kind)
        ):
            raise ValueError(
                f"Only per-request runtime kinds are minted on demand: {runtime_kind}"
            )
        if runtime_kind in self._runtime_factories:
            raise ValueError(f"Runtime factory is already registered: {runtime_kind}")
        self._runtime_factories[runtime_kind] = factory

    def _observe_port_send(
        self,
        source_id: str,
        target_id: str,
        package: dict,
        outcome: str = "",
    ) -> None:
        """Record one port send so developer mode sees runtime-to-runtime traffic.

        Ports are the reason the Orchestrator can watch everything: this traffic never
        touches the event bus, so without this tap it would be invisible.

        The whole package is recorded, not just its data type. A log saying
        `shell_execution.tool.exec` without the tool, arguments or signature says an
        exchange happened but not what it was — which is no use for the thing
        developer mode exists to answer.

        `outcome` says what became of the send. A refused one is recorded as well as an
        accepted one: a message to a target that is gone is the line a trace most wants,
        and it was previously the only line that never appeared.
        """

        recorder = self._activity_recorder
        if recorder is None:
            return
        data_type, data = read_package(package)
        recorder.record(
            "port",
            build_workflow_package(
                InboundDataType.RUNTIME_INSTRUCTION,
                RuntimeInstructionRequest(
                    runtime_id=target_id,
                    content=json.dumps(
                        {
                            "from": source_id,
                            "to": target_id,
                            "data_type": getattr(data_type, "value", None),
                            "outcome": outcome,
                            "data": _describe(data),
                        },
                        ensure_ascii=False,
                        sort_keys=True,
                    ),
                ),
                source=Source.ORCHESTRATOR,
            ),
        )

    def _start_activity_recorder(self, workspace: "Workspace") -> None:
        """Begin recording bus traffic when developer mode is on.

        Two switches, in precedence order. `core.develop_mode` is the orchestrator's
        own: it records runtime-to-runtime traffic regardless of what any frontend
        wants, which is what lets recording be turned on for a backend nobody is
        attached to. `cli.develop_mode` is the frontend's protocol trace, and is
        honoured as a fallback so a config that only sets it keeps working — turning
        on the frontend trace has always implied wanting the backend record too.
        """

        try:
            raw = json.loads(
                (Path(workspace.root) / "config.json").read_text(encoding="utf-8")
            )
            sections = raw if isinstance(raw, dict) else {}
            core_section = sections.get("core")
            enabled = bool(
                isinstance(core_section, dict) and core_section.get("develop_mode")
            )
            if not enabled:
                cli_section = sections.get("cli")
                enabled = bool(
                    isinstance(cli_section, dict) and cli_section.get("develop_mode")
                )
        except Exception:  # noqa: BLE001
            enabled = False
        if not enabled:
            return
        try:
            self._activity_recorder = ActivityRecorder(
                Path(workspace.root) / "dev_act_records"
            )
            self._bus.set_recorder(self._activity_recorder)
        except Exception:  # noqa: BLE001
            # Recording is observational: failing to start it must not stop startup.
            self._activity_recorder = None

    def _handle_workspace_init(self, request: PortPackage) -> None:
        """Establish the workspace and bind the services to it.

        This is the first step of startup. On success the orchestrator becomes
        usable; on failure it reports the error and **stops** — a backend with no
        usable workspace has nothing meaningful to serve.
        """

        path = getattr(request.payload, "path", None)
        try:
            if not isinstance(path, str) or not path.strip():
                raise WorkspaceError("Field 'path' must be a non-empty string.")
            workspace = initialize_workspace(path)
            core_config = load_core_config(workspace)
            self._stream_activity = bool(core_config.get("stream_activity", False))
            context = self._context_factory(workspace, core_config)
        except Exception as exc:  # noqa: BLE001
            self._reject(request, f"Workspace initialization failed: {exc}", code="INIT_FAILED")
            self._stop_requested = True
            self._bus.close_input()
            return

        self._workspace = workspace
        self._ctx = context
        self._start_activity_recorder(workspace)
        self._exec_tools = context.exec_tool_registry
        self._internet_tools = context.internet_tool_registry
        self._memory_tools = context.module_manager.memory_hooks.tools
        self._runtime_registry = context.runtime_registry
        self._runtime_router = RuntimeRouter(context.runtime_registry)
        context.subagent_service.set_result_sink(self._submit_background_result)
        # A subagent builds its own sink rather than borrowing the parent's live
        # object, correlated to the request that asked for it. Everything it emits
        # then travels the same outbound route as everything else.
        context.subagent_service.set_event_sink_factory(
            lambda signature: GatewayEventSink(
                signature,
                publish=self._publish,
            )
        )
        # Runtimes are created by the Orchestrator, not by whoever wants one. A
        # caller asks its conduit — `create_runtime(kind)` for work needing a runtime
        # of its own, `get_any_port(kind)` for a shared capability — and these decide
        # what it gets (refactor.md G6).
        self.register_runtime_factory(
            "subagent",
            context.subagent_service.create_subagent_runtime,
        )
        for runtime_kind in context.module_manager.runtime_kinds:
            self.register_runtime_factory(
                runtime_kind,
                lambda session_id, source_runtime_id, kind=runtime_kind: (
                    context.module_manager.create_runtime(
                        kind,
                        session_id,
                        source_runtime_id,
                    )
                ),
            )
        # No attachment here: a frontend asks for its own port with
        # `request.interface.attach`. Until one does, `_publish` has nobody to address
        # and writes to the plane, which is what keeps a frontend that never
        # handshakes working.
        # The context's broker, not a second one: a confirmation waited on here
        # and resolved there would never meet.
        self._runtime_subscription_remove = context.runtime_registry.subscribe(
            self._on_runtime_updated
        )
        try:
            # Recovery, then rehydration, in that order and in one place. Reconciling
            # refuses to run once any runtime exists, so it has to precede the hosts.
            # This is the only composition that owns runtimes, which is why it is the
            # only one that recovers. Shell jobs are not recovered here: a session's
            # jobs are recovered on request (`shell_job_recover`).
            from aiix.bootstrap import recover_startup_runtimes

            recover_startup_runtimes(
                runtime_registry=context.runtime_registry,
                runtimes=context.storage.runtimes,
                session_service=context.session_service,
            )
            self._rehydrate_session_hosts()
            # After recovery, so reconciliation sees the record list it expects, and
            # before any session can ask for a tool: one per orchestrator (`D7`).
            self._ensure_tool_runtime()
            self._ensure_internet_runtime()
            if self._memory_tools is not None:
                self._ensure_memory_runtime()
            context.shell_execution.set_result_sink(self._submit_background_result)
            # The monitor list, read once: jobs an earlier run left unfinished wait
            # for the user's decision (`request.shell_jobs.recover`).
            pending_job_recovery = context.shell_execution.prepare_startup()
        except Exception as exc:  # noqa: BLE001
            context.stop()
            self._workspace = None
            self._ctx = None
            self._exec_tools = None
            self._internet_tools = None
            self._memory_tools = None
            self._runtime_registry = None
            self._runtime_router = None
            if self._runtime_subscription_remove is not None:
                self._runtime_subscription_remove()
                self._runtime_subscription_remove = None
            self._reject(
                request,
                f"Workspace runtime recovery failed: {exc}",
                code="INIT_FAILED",
            )
            self._stop_requested = True
            self._bus.close_input()
            return

        self._accept(request, "Workspace ready.")
        self._reply(
            request,
            FrontendDataType.WORKSPACE_STATUS,
            WorkspaceStatus(
                status="ready",
                root=str(workspace.root),
                paths=workspace.to_dict(),
                pending_job_recovery=pending_job_recovery,
            ),
        )

    # -- Fast, runtime-independent requests -------------------------------------

    def _handle_orchestrator_status(self, request: PortPackage) -> None:
        """Summarize every runtime and module the orchestrator manages.

        Answered before workspace init too, as an `idle` summary with no workspace,
        so it doubles as a liveness probe that never waits on runtime work.
        """

        summary = self._orchestrator_status()
        self._accept(request, "Request accepted.")
        self._reply(request, FrontendDataType.ORCHESTRATOR_STATUS, summary)

    def _orchestrator_status(self) -> OrchestratorStatus:
        """Build the orchestrator status summary from live state."""

        if self._ctx is None or self._runtime_registry is None:
            return OrchestratorStatus(status="idle")
        states = self._runtime_registry.list_states()
        module_errors = self._ctx.module_manager.module_errors()
        modules = tuple(
            ModuleState(
                module_id=module_id,
                status="error" if module_id in module_errors else "idle",
                message=module_errors.get(module_id, ""),
            )
            for module_id in self._ctx.module_manager.loaded_module_ids()
        )
        live = {state.status for state in states}
        if "error" in live or module_errors:
            status = "error"
        elif "active" in live:
            status = "active"
        else:
            status = "idle"
        scheduler = self._ctx.runtime_scheduler.snapshot()
        return OrchestratorStatus(
            status=status,
            workspace=str(self._workspace.root) if self._workspace is not None else "",
            runtimes=tuple(_runtime_state(state) for state in states),
            modules=modules,
            scheduler=SchedulerState(
                active_runtimes=scheduler.active_runtimes,
                active_operations=scheduler.active_operations,
                active_shell_jobs=scheduler.active_shell_jobs,
                waiting_admissions=scheduler.waiting_admissions,
            ),
            retention_errors=tuple(self._ctx.runtime_retention.last_report.errors),
        )

    def _handle_temp_status(self, request: PortPackage) -> None:
        """Report temp usage so the frontend can ask before broad cleanup.

        Measuring walks every temp root, so it runs off the dispatch thread: every
        session start asks for it, and requests behind it (the startup secret
        status) must not wait for the walk. The report closes the request when done.
        """

        retention = self._ctx.runtime_retention
        self._accept(request, "Temp storage status requested.")

        def report() -> None:
            try:
                snapshot = retention.temp_status()
            except Exception as exc:  # noqa: BLE001
                self._reject(
                    request,
                    f"Temp storage status failed: {exc}",
                    code="REQUEST_FAILED",
                )
                return
            self._reply(
                request,
                FrontendDataType.TEMP_STORAGE_STATUS,
                TempStorageStatus(
                    total_bytes=snapshot.total_bytes,
                    reclaimable_bytes=snapshot.reclaimable_bytes,
                    limit_bytes=snapshot.limit_bytes,
                    cleanup_confirmation_required=(
                        snapshot.cleanup_confirmation_required
                    ),
                ),
            )

        threading.Thread(target=report, name="aiix-temp-status", daemon=True).start()

    def _handle_cost_today(self, request: PortPackage) -> None:
        """Report today's organization spend from each provider's admin cost API.

        The provider calls are network-bound, so they run off the dispatch thread:
        the handshake goes out now and the report closes the request when it lands.
        A provider without an admin key or with a failed query is reported in the
        result rather than failing the request.
        """

        org_cost = self._ctx.org_cost
        self._accept(request, "Organization cost requested.")

        def report() -> None:
            try:
                day = org_cost.today()
            except Exception as exc:  # noqa: BLE001
                self._reject(
                    request,
                    f"Organization cost query failed: {exc}",
                    code="REQUEST_FAILED",
                )
                return
            self._reply(
                request,
                FrontendDataType.COST_REPORT,
                CostReport(
                    date=day.date,
                    providers=tuple(
                        ProviderCost(
                            provider=item.provider,
                            status=item.status,
                            amount_usd=item.amount_usd,
                            message=item.message,
                        )
                        for item in day.providers
                    ),
                ),
            )

        threading.Thread(target=report, name="aiix-cost-today", daemon=True).start()

    def _handle_temp_cleanup(self, request: PortPackage) -> None:
        """Delete only eligible inactive artifacts after frontend confirmation."""

        payload = request.payload
        if not isinstance(payload, TempCleanupRequest) or not payload.confirmed:
            self._reject(
                request,
                "Temp cleanup requires explicit user confirmation.",
                code="CONFIRMATION_REQUIRED",
            )
            return
        snapshot = self._ctx.runtime_retention.cleanup_confirmed()
        self._accept(request, "Temp cleanup completed.")
        self._reply(
            request,
            FrontendDataType.TEMP_STORAGE_STATUS,
            TempStorageStatus(
                total_bytes=snapshot.total_bytes,
                reclaimable_bytes=snapshot.reclaimable_bytes,
                limit_bytes=snapshot.limit_bytes,
                cleanup_confirmation_required=(
                    snapshot.cleanup_confirmation_required
                ),
                reclaimed_bytes=snapshot.reclaimed_bytes,
                deleted_artifacts=snapshot.deleted_artifacts,
            ),
        )

    def _handle_shell_jobs_recover(self, request: PortPackage) -> None:
        """Recover or discard the unfinished jobs found at startup, as the user chose."""

        payload = request.payload
        decision = getattr(payload, "decision", None)
        if not isinstance(payload, ShellJobRecovery) or decision not in {
            "recover",
            "discard",
        }:
            self._reject(
                request,
                "Field 'decision' must be 'recover' or 'discard'.",
                code="INVALID_REQUEST",
            )
            return
        shell_execution = self._ctx.shell_execution
        if decision == "recover":
            counts = shell_execution.recover_pending()
        else:
            counts = shell_execution.discard_pending()
        self._accept(request, "Shell job recovery completed.")
        self._reply(
            request,
            FrontendDataType.SHELL_JOBS_RECOVERY,
            ShellJobRecoveryStatus(decision=decision, **counts),
        )

    # -- Frontend runtime controls ---------------------------------------------

    def _handle_runtime_list(self, request: PortPackage) -> None:
        """Return the complete live/durable runtime tree for one session."""

        session_id = self._runtime_request_session(request)
        if session_id is None:
            return
        assert self._runtime_registry is not None
        states = tuple(
            _runtime_state(state)
            for state in self._runtime_registry.list_session_states(session_id)
        )
        self._accept(request, "Runtime catalog ready.", session_id=session_id)
        self._reply(
            request,
            FrontendDataType.RUNTIME_CATALOG,
            RuntimeCatalog(runtimes=states),
            session_id=session_id,
        )

    def _handle_runtime_status(self, request: PortPackage) -> None:
        """Return one live snapshot or durable terminal runtime record."""

        session_id = self._runtime_request_session(request)
        if session_id is None:
            return
        payload = request.payload
        if not isinstance(payload, RuntimeStatusRequest) or not payload.runtime_id.strip():
            self._reject(request, "A runtime_id is required for runtime status.")
            return
        reply = self._route_frontend_runtime(
            request,
            session_id,
            payload.runtime_id,
            RuntimeMessageType.STATUS_GET,
        )
        if reply is None or reply.message_type is not RuntimeMessageType.STATUS:
            self._reject(request, _runtime_route_message(reply), code="RUNTIME_UNAVAILABLE")
            return
        state = getattr(reply.payload, "value", None)
        if not isinstance(state, (RuntimeSnapshot, RuntimeRecord)):
            self._reject(request, "Runtime router returned an invalid status.")
            return
        self._accept(request, "Runtime status ready.", session_id=session_id)
        self._reply(
            request,
            FrontendDataType.RUNTIME_STATUS,
            RuntimeStatusPayload(runtime=_runtime_state(state)),
            session_id=session_id,
        )

    def _handle_runtime_cancel(self, request: PortPackage) -> None:
        """Cancel runtime work after validating session ownership."""

        session_id = self._runtime_request_session(request)
        if session_id is None:
            return
        payload = request.payload
        if not isinstance(payload, RuntimeCancelRequest) or not payload.runtime_id.strip():
            self._reject(request, "A runtime_id is required for runtime cancellation.")
            return
        status_reply = self._route_frontend_runtime(
            request,
            session_id,
            payload.runtime_id,
            RuntimeMessageType.STATUS_GET,
        )
        if status_reply is None or status_reply.message_type is not RuntimeMessageType.STATUS:
            self._reject(
                request,
                _runtime_route_message(status_reply),
                code="RUNTIME_UNAVAILABLE",
            )
            return
        self._accept(request, "Runtime cancellation accepted.", session_id=session_id)
        reply = self._route_frontend_runtime(
            request,
            session_id,
            payload.runtime_id,
            RuntimeMessageType.CANCEL,
            RuntimeCancel(reason=payload.reason, terminate=payload.terminate),
        )
        snapshot = self._runtime_registry.snapshot(payload.runtime_id)
        accepted = reply is not None and reply.message_type is RuntimeMessageType.ACCEPTED
        self._reply(
            request,
            FrontendDataType.RUNTIME_CONTROL,
            RuntimeControl(
                action="cancel",
                runtime_id=payload.runtime_id,
                status=(snapshot.status if snapshot is not None else "unknown"),
                accepted=accepted,
                message=("Cancellation requested." if accepted else _runtime_route_message(reply)),
            ),
            session_id=session_id,
            # Cancellation is answered once and this is the answer.
            final=True,
        )

    def _handle_runtime_instruction(self, request: PortPackage) -> None:
        """Deliver an instruction to a live runtime's safe-checkpoint mailbox."""

        session_id = self._runtime_request_session(request)
        if session_id is None:
            return
        payload = request.payload
        if (
            not isinstance(payload, RuntimeInstructionRequest)
            or not payload.runtime_id.strip()
            or not payload.content.strip()
        ):
            self._reject(
                request,
                "A runtime_id and non-empty instruction are required.",
            )
            return
        status_reply = self._route_frontend_runtime(
            request,
            session_id,
            payload.runtime_id,
            RuntimeMessageType.STATUS_GET,
        )
        state = getattr(getattr(status_reply, "payload", None), "value", None)
        if (
            status_reply is None
            or status_reply.message_type is not RuntimeMessageType.STATUS
            or not isinstance(state, (RuntimeSnapshot, RuntimeRecord))
        ):
            self._reject(
                request,
                _runtime_route_message(status_reply),
                code="RUNTIME_UNAVAILABLE",
            )
            return
        if state.runtime_kind != "agent":
            self._reject(
                request,
                "Frontend instructions are supported only by the session Agent Runtime.",
                code="RUNTIME_UNSUPPORTED",
            )
            return

        accepted = False

        def emit_accepted() -> None:
            nonlocal accepted
            self._accept(request, "Runtime instruction accepted.", session_id=session_id)
            accepted = True

        outcome = self.io.get_port(payload.runtime_id).send(
            build_package(
                AgentRuntimeModule.PortDataType.SESSION_INPUT,
                content=payload.content,
                request=request,
                runtime_control=True,
                runtime_id=payload.runtime_id,
            ),
            on_queued=emit_accepted,
        )
        if outcome != PORT_ACCEPTED:
            if not accepted:
                self._reject(
                    request,
                    _port_send_message(outcome),
                    code="RUNTIME_UNAVAILABLE",
                )
            return
        self._reply(
            request,
            FrontendDataType.RUNTIME_CONTROL,
            RuntimeControl(
                action="instruction",
                runtime_id=payload.runtime_id,
                status="queued",
                message="Instruction queued.",
            ),
            session_id=session_id,
            # Not the answer: `applied` or `rejected` follows and closes this.
            final=False,
        )

    def _handle_runtime_subscribe(self, request: PortPackage) -> None:
        """Enable or disable lifecycle projections for a session runtime scope."""

        session_id = self._runtime_request_session(request)
        if session_id is None:
            return
        payload = request.payload
        if not isinstance(payload, RuntimeSubscribeRequest):
            self._reject(request, "A runtime subscription payload is required.")
            return
        runtime_id = payload.runtime_id.strip() if payload.runtime_id else None
        if runtime_id is not None:
            reply = self._route_frontend_runtime(
                request,
                session_id,
                runtime_id,
                RuntimeMessageType.STATUS_GET,
            )
            if reply is None or reply.message_type is not RuntimeMessageType.STATUS:
                self._reject(
                    request,
                    _runtime_route_message(reply),
                    code="RUNTIME_UNAVAILABLE",
                )
                return
        with self._lock:
            watched = self._runtime_watches.setdefault(session_id, set())
            if runtime_id is None:
                if payload.enabled:
                    self._runtime_watch_all.add(session_id)
                else:
                    self._runtime_watch_all.discard(session_id)
                    watched.clear()
            elif payload.enabled:
                watched.add(runtime_id)
            else:
                watched.discard(runtime_id)
            if not watched:
                self._runtime_watches.pop(session_id, None)
        self._accept(request, "Runtime subscription updated.", session_id=session_id)
        self._reply(
            request,
            FrontendDataType.RUNTIME_SUBSCRIPTION,
            RuntimeSubscription(runtime_id=runtime_id, enabled=payload.enabled),
            session_id=session_id,
        )

    def _runtime_request_session(self, request: PortPackage) -> str | None:
        """Validate that a frontend runtime request names a durable session."""

        session_id = request.session_id
        if not session_id:
            self._reject(request, "A session_id is required for runtime control.")
            return None
        try:
            self._ctx.session_service.get_session(session_id)
        except Exception as exc:  # noqa: BLE001
            self._reject(request, str(exc), code="UNKNOWN_SESSION")
            return None
        return session_id

    def _route_frontend_runtime(
        self,
        request: PortPackage,
        session_id: str,
        runtime_id: str,
        message_type: RuntimeMessageType,
        payload=None,
    ):
        """Adapt a frontend query or control request to the internal runtime router.

        Queries and control only. Delivery goes through a port.
        """

        if self._runtime_router is None:
            return None
        return self._runtime_router.route(
            RuntimeMessage(
                message_type=message_type,
                source_runtime_id=None,
                target_runtime_id=runtime_id,
                session_id=session_id,
                signature=request.signature or new_message_id("runtime_control"),
                payload=payload if payload is not None else RuntimeEmpty(),
            )
        )

    def _on_runtime_updated(self, snapshot: RuntimeSnapshot) -> None:
        """Project opt-in live lifecycle updates to the attached frontends."""

        session_id = self._owning_session_id(snapshot)
        if session_id is None:
            return
        with self._lock:
            watched = (
                session_id in self._runtime_watch_all
                or snapshot.runtime_id
                in self._runtime_watches.get(session_id, set())
            )
        if not watched:
            return
        self._publish(
            build_workflow_package(
                FrontendDataType.RUNTIME_UPDATED,
                RuntimeUpdated(runtime=_runtime_state(snapshot)),
                source=Source.ORCHESTRATOR,
                session_id=session_id,
                final=False,
            )
        )

    def _owning_session_id(self, snapshot: RuntimeSnapshot) -> str | None:
        """Return the session whose work this runtime is doing, or None.

        A subscription watches a *session*, but a job no longer belongs to one (`D7`)
        — it belongs to the agent it reports to, which does. Reading `session_id`
        straight off the snapshot silently stopped projecting job lifecycle to the
        frontend that had asked to watch it: the watch matched nothing, so nothing was
        wrong, and nothing arrived.

        The shared tool runtime resolves to None and is deliberately not projected: it
        is nobody's, so there is no session whose watcher it belongs to.
        """

        if snapshot.session_id:
            return snapshot.session_id
        registry = self._runtime_registry
        if registry is None:
            return None
        return registry.owning_session_id(snapshot.runtime_id)

    def _handle_session_create(self, request: PortPackage) -> None:
        """Create one new session."""

        payload = request.payload
        session = self._ctx.session_service.create_session(
            title=str(getattr(payload, "title", None) or "New Session"),
            session_config=getattr(payload, "session_config", None),
            workspace=getattr(payload, "workspace", None),
        )
        session = self._ensure_session_runtimes(session.session_id)
        # The frontend's current session occupies the memory file for writing.
        self._occupy_memory(session.session_id)
        self._accept(request, "Session created.", session_id=session.session_id)
        self._reply(
            request,
            FrontendDataType.SESSION_STATUS,
            SessionStatus(
                status="created",
                engine=self._ctx.session_service.session_agent_engine(session),
            ),
            session_id=session.session_id,
        )
        # A frontend now shows this session, so its job notices are delivered.
        self._ctx.shell_execution.open_session(session.session_id)

    def _handle_session_list(self, request: PortPackage) -> None:
        """Return newest-first summaries of all durable sessions."""

        sessions = [
            session
            for session in self._ctx.session_service.list_sessions()
            if session.command_tool_calls
            or any(
                _is_visible_chat_message(message)
                for message in _main_agent(session).messages
            )
        ]
        summaries = tuple(
            {
                "session_id": session.session_id,
                "title": session.title,
                "status": session.status,
                "updated_at": session.updated_at,
                "message_count": (
                    sum(
                        _is_visible_chat_message(message)
                        for message in _main_agent(session).messages
                    )
                    + len(session.command_tool_calls) * 2
                ),
                "assistant_count": sum(
                    message.role == "agent"
                    and message.origin == "agent"
                    and not message.tool_calls
                    for message in _main_agent(session).messages
                ),
                "latest_message_role": next(
                    (
                        message.role
                        for message in reversed(_main_agent(session).messages)
                        if _is_visible_chat_message(message)
                    ),
                    None,
                ),
                "last_turn_status": (
                    _last_turn_status(_main_agent(session))
                ),
                "preview": next(
                    (
                        " ".join(message.content.split())[:100]
                        for message in reversed(_main_agent(session).messages)
                        if _is_visible_chat_message(message) and message.content.strip()
                    ),
                    (
                        f"/core.tool_call.{session.command_tool_calls[-1].tool_name}"
                        if session.command_tool_calls
                        else ""
                    ),
                ),
            }
            for session in sessions
        )
        self._accept(request, "Session catalog ready.")
        self._reply(
            request,
            FrontendDataType.SESSION_CATALOG,
            SessionCatalog(sessions=summaries),
        )

    def _handle_session_resume(self, request: PortPackage) -> None:
        """Reactivate one durable session and return its visible history."""

        payload = request.payload
        session_id = (
            payload.session_id if isinstance(payload, SessionResume) else request.session_id
        )
        if not isinstance(session_id, str) or not session_id:
            self._reject(request, "A session_id is required to resume a session.")
            return
        if self.has_active_run(session_id):
            self._reply(
                request,
                FrontendDataType.ACCEPTED,
                Accepted(
                    request_type=request.data_type.value,
                    summary="The session is busy with an active run.",
                    status="busy",
                ),
                session_id=session_id,
                # A refusal is the whole answer; nothing follows it.
                final=True,
            )
            return
        try:
            session = self._ctx.session_service.touch_session(session_id, status="active")
            session = self._ensure_session_runtimes(session_id)
        except RuntimeError as exc:
            self._reject(request, str(exc), code="REQUEST_FAILED")
            return

        self._occupy_memory(session_id)
        self._accept(request, "Session resumed.", session_id=session_id)
        main_agent = _main_agent(session)
        self._reply(
            request,
            FrontendDataType.SESSION_RESUMED,
            SessionResumed(
                title=session.title,
                status=session.status,
                updated_at=session.updated_at,
                main_runtime_id=session.main_runtime_id,
                agents={
                    runtime_id: agent.to_dict(
                        is_main=runtime_id == session.main_runtime_id
                    )
                    for runtime_id, agent in session.agents.items()
                },
                session_config=self._ctx.session_service.get_agent_config(
                    session_id,
                    main_agent.runtime_id,
                ),
                session_metadata=dict(session.session_metadata),
                command_tool_calls=tuple(
                    record.to_dict() for record in session.command_tool_calls
                ),
                messages=tuple(
                    {
                        "role": (
                            "assistant" if message.role == "agent" else message.role
                        ),
                        "content": message.content,
                        "created_at": message.created_at,
                    }
                    for message in main_agent.messages
                    if _is_visible_chat_message(message)
                ),
                engine=self._ctx.session_service.session_agent_engine(session),
            ),
            session_id=session_id,
        )
        # After the reply, so the restored history renders before anything a waiting
        # notice wakes: completions held while the session was closed arrive now.
        self._ctx.shell_execution.open_session(session_id)

    def _handle_session_config_update(self, request: PortPackage) -> None:
        """Merge a validated configuration update into an existing session."""

        session_id = request.session_id
        if not session_id:
            self._reject(request, "A session_id is required to update session config.")
            return
        payload = request.payload
        if not isinstance(payload, SessionConfigUpdate):
            self._reject(request, "A session_config object is required.")
            return
        if self.has_active_run(session_id):
            self._reply(
                request,
                FrontendDataType.ACCEPTED,
                Accepted(
                    request_type=request.data_type.value,
                    summary="The session is busy with an active run.",
                    status="busy",
                    active_signature=_active_signature(
                        self._session_runtime(session_id, "agent")
                    ),
                ),
                session_id=session_id,
                final=True,
            )
            return
        session = self._ctx.session_service.update_session_config(
            session_id,
            payload.session_config,
        )
        self._accept(request, "Session configuration updated.", session_id=session_id)
        self._reply(
            request,
            FrontendDataType.SESSION_UPDATED,
            _session_updated_payload(session, title_source="frontend"),
            session_id=session_id,
        )

    def _occupy_memory(self, session_id: str) -> None:
        """Give `session_id` the memory write lease; the session it replaces ended."""

        if self._ctx.session_service.get_agent_config(session_id).get("enable_memory", True):
            self._ctx.module_manager.memory_event("session_open", session_id)

    def _handle_session_stop(self, request: PortPackage) -> None:
        """Stop a session, cancelling any run still active on it."""

        session_id = request.session_id
        if not session_id:
            self._reject(request, "A session_id is required to stop a session.")
            return

        if self._ctx is not None:
            self._ctx.shell_execution.cancel_session(session_id, "session stopped")
        if self._runtime_registry is not None:
            self._runtime_registry.stop_session(session_id, "session stopped")
        if self._ctx is not None:
            self._ctx.module_manager.memory_event("session_close", session_id)
        try:
            self._ctx.session_service.touch_session(session_id, status="stopped")
        except RuntimeError as exc:
            self._reject(request, str(exc), code="REQUEST_FAILED")
            return

        self._accept(request, "Session stopped.", session_id=session_id)
        self._reply(
            request,
            FrontendDataType.SESSION_STATUS,
            SessionStatus(status="stopped"),
            session_id=session_id,
        )

    def _handle_secret_set(self, request: PortPackage) -> None:
        """Store or clear a model-provider secret in the in-memory secret store."""

        payload = request.payload
        secret_name = str(getattr(payload, "secret_name", None) or DEFAULT_SECRET_NAME)
        value = getattr(payload, "value", None)

        if isinstance(value, str) and value.strip():
            self._ctx.secret_store.set_secret(secret_name, value.strip())
            summary = "Secret stored."
        else:
            self._ctx.secret_store.clear_secret(secret_name)
            summary = "Secret cleared."

        self._accept(request, summary)
        self._emit_secret_status(request, secret_name)

    def _handle_secret_status(self, request: PortPackage) -> None:
        """Report whether a named secret is available, adopting one from the env."""

        secret_name = str(getattr(request.payload, "secret_name", None) or DEFAULT_SECRET_NAME)
        load_secret_from_environment(self._ctx.secret_store, secret_name)
        self._accept(request, "Secret status.")
        self._emit_secret_status(request, secret_name)

    def _emit_secret_status(self, request: PortPackage, secret_name: str) -> None:
        """Emit the current status of one named secret (never the raw value)."""

        self._reply(
            request,
            FrontendDataType.SECRET_STATUS,
            SecretStatus(
                secret_name=secret_name,
                is_set=self._ctx.secret_store.has_secret(secret_name),
                masked=self._ctx.secret_store.get_masked_secret(secret_name),
            ),
        )

    def _handle_tool_confirm(self, request: PortPackage) -> None:
        """Answer the open confirmation request a paused agent is waiting on.

        There is no confirmation broker any more. The agent that asked holds the
        pending entry in its own `RuntimeRequestController` (`D1`/`D2`), and the
        durable interaction record is the index of what is awaiting a decision — so a
        decision is delivered the same way every other answer is, by responding to an
        open request. What is gone is a second wake-by-signature channel that could be
        instantiated twice and silently strand a turn.
        """

        if not request.session_id or not isinstance(request.payload, ToolConfirm):
            self._reject(request, "A session_id and tool confirmation are required.")
            return
        if self._ctx is None or self._runtime_registry is None:
            self._reject(request, "Tool confirmation service is unavailable.")
            return

        signature = request.payload.signature
        decision = request.payload.decision.strip().lower()
        if decision not in {"approve", "reject"}:
            self._reject(
                request,
                "Decision must be 'approve' or 'reject'.",
                code="INVALID_DECISION",
            )
            return

        interaction = self._ctx.session_service.get_pending_tool_interaction(
            request.session_id,
            signature,
        )
        if interaction is None:
            # Nothing pending. If the *last* resolved interaction is this one, the
            # decision is late rather than invented — a frontend answering the prompt
            # it already answered. Only the latest is retained, by design: the durable
            # record is the index, and it is deliberately bounded. An older replay
            # reports `unknown`, which was `stale` while a 2048-entry ring existed.
            last = self._ctx.session_service.last_tool_interaction(request.session_id)
            already_resolved = (
                isinstance(last, dict) and str(last.get("signature") or "") == signature
            )
            self._reject(
                request,
                (
                    "Tool confirmation was already resolved."
                    if already_resolved
                    else "Unknown tool confirmation signature."
                ),
                code=(
                    "STALE_TOOL_CONFIRMATION"
                    if already_resolved
                    else "UNKNOWN_TOOL_CONFIRMATION"
                ),
            )
            return

        options = {
            str(option).strip().lower()
            for option in interaction.get("confirmation_options", []) or []
        }
        if options and decision not in options:
            self._reject(
                request,
                "Decision must be 'approve' or 'reject'.",
                code="INVALID_DECISION",
            )
            return

        runtime = self._runtime_registry.get(str(interaction.get("runtime_id") or ""))
        confirm_signature = AgentRuntime.confirmation_signature(signature)
        pending = (
            runtime.requests.get(confirm_signature) if runtime is not None else None
        )
        # A durable record with no open request behind it means the waiter has already
        # moved on -- answered, cancelled, or gone with its runtime. That is `stale`,
        # not `unknown`: the signature was real.
        if runtime is None or pending is None or pending.status in TERMINAL_REQUEST_STATUSES:
            self._reject(
                request,
                "Tool confirmation was already resolved.",
                code="STALE_TOOL_CONFIRMATION",
            )
            return

        runtime.requests.respond(
            confirm_signature,
            ToolApprovalDecision(
                approved=decision == "approve",
                rejection_reason=(
                    request.payload.rejection_reason.strip()
                    if decision == "reject"
                    and isinstance(request.payload.rejection_reason, str)
                    and request.payload.rejection_reason.strip()
                    else None
                ),
            ),
            final=True,
            success=True,
        )
        self._accept(request, "Tool confirmation accepted.")

    # -- Runtime ownership -----------------------------------------------------

    def _rehydrate_session_hosts(self) -> None:
        """Recreate stable session runtimes before accepting workspace work."""

        if self._ctx is None:
            raise RuntimeError("The application context is not initialized.")
        for session in self._ctx.session_service.list_sessions():
            if session.status == "stopped":
                continue
            self._ensure_session_runtimes(session.session_id)

    def _ensure_session_runtimes(self, session_id: str):
        """Create or rehydrate the session-lifetime agent and tool runtimes."""

        if self._ctx is None or self._runtime_registry is None:
            raise RuntimeError("The runtime registry is not initialized.")
        session = self._ctx.session_service.get_session(session_id)
        main_runtime_id = session.main_runtime_id

        if self._runtime_registry.get(main_runtime_id) is None:
            self._runtime_registry.create(
                runtime_kind="agent",
                session_id=session_id,
                runtime_id=main_runtime_id,
                module=AgentRuntimeModule(
                    self._ctx.main_agent_runtime_factory(session),
                    self._turn_executor(),
                ),
                max_operations=1,
            )
            main_runtime = self._runtime_registry.get(main_runtime_id)
            if main_runtime is not None:
                main_runtime.set_inbox_pending_handler(self._wake_runtime)
        return session

    def _ensure_tool_runtime(self) -> RuntimeObject:
        """Return the orchestrator's single tool runtime, creating it if needed.

        One per orchestrator, not per session (`D7`): a session scopes agent runtimes,
        and a tool runtime is not one. Every agent in every session reaches this same
        instance through `get_any_port("shell_execution")` -- as a capability, never by
        name -- so nothing has to know there is only one.

        It is created eagerly at workspace init, so this is a lookup in practice. The
        creation path stays for the case where a caller arrives before init has run.
        """

        if self._runtime_registry is None:
            raise RuntimeError("The runtime registry is not initialized.")
        with self._lock:
            runtime_id = self._tool_runtime_id
        if runtime_id is not None:
            existing = self._runtime_registry.get(runtime_id)
            if existing is not None:
                return existing
        module = ShellExecutionRuntime(
            self._execute_shell_runtime_operation,
            self._ctx.shell_execution,
            self._tool_operation_concurrency_class,
        )
        runtime = self._runtime_registry.create(
            runtime_kind="shell_execution",
            # No session: this runtime belongs to the orchestrator. Work carries the
            # session it belongs to, per operation.
            session_id=None,
            module=module,
            # The wrapper permits nested coordination operations (delegation may
            # call back into shell/apply_patch). Tool policy remains exclusive by
            # default at the handler/resource layer when parallel dispatch lands.
            max_operations=8,
        )
        runtime.set_inbox_pending_handler(self._drain_tool_inbox)
        module.start(runtime.conduit)
        with self._lock:
            self._tool_runtime_id = runtime.runtime_id
        return runtime

    def _ensure_internet_runtime(self) -> RuntimeObject:
        """Return the orchestrator-owned shared parallel internet runtime."""

        if self._runtime_registry is None or self._ctx is None:
            raise RuntimeError("The runtime registry is not initialized.")
        with self._lock:
            runtime_id = self._internet_runtime_id
        if runtime_id is not None:
            existing = self._runtime_registry.get(runtime_id)
            if existing is not None:
                return existing
        module = InternetAccessRuntime(self._execute_internet_runtime_operation)
        runtime = self._runtime_registry.create(
            runtime_kind="internet_access",
            session_id=None,
            module=module,
            max_operations=self._ctx.internet_access.policy.max_parallel_requests,
        )
        runtime.set_inbox_pending_handler(self._drain_internet_inbox)
        with self._lock:
            self._internet_runtime_id = runtime.runtime_id
        return runtime

    def _ensure_memory_runtime(self) -> RuntimeObject:
        """Return the orchestrator-owned shared memory runtime."""

        if self._runtime_registry is None or self._ctx is None:
            raise RuntimeError("The runtime registry is not initialized.")
        with self._lock:
            runtime_id = self._memory_runtime_id
        if runtime_id is not None:
            existing = self._runtime_registry.get(runtime_id)
            if existing is not None:
                return existing
        module = MemoryRuntime(self._execute_memory_runtime_operation)
        runtime = self._runtime_registry.create(
            runtime_kind=self._ctx.module_manager.memory.runtime_kind,
            session_id=None,
            module=module,
            max_operations=MEMORY_MAX_OPERATIONS,
        )
        runtime.set_inbox_pending_handler(self._drain_memory_inbox)
        with self._lock:
            self._memory_runtime_id = runtime.runtime_id
        return runtime

    def _drain_memory_inbox(self, runtime_id: str) -> None:
        """Start queued memory operations while the shared runtime has capacity."""

        if self._runtime_registry is None:
            return
        runtime = self._runtime_registry.get(runtime_id)
        if runtime is None:
            return
        while instructions := runtime.drain_instructions(max_items=1):
            instruction = instructions[0]
            data_type, data = read_package(instruction.payload)
            if data_type is MemoryRuntime.PortDataType.UPDATE:
                self._apply_tool_update(runtime, data)
                continue
            if (
                data_type is not None
                and data_type is not MemoryRuntime.PortDataType.TOOL_EXEC
            ):
                raise NotImplementedError(
                    "Memory runtime has no handler for port data type "
                    f"'{data_type.value}'."
                )
            request = instruction.payload
            if not isinstance(request, PortPackage):
                continue
            if not self._handle_memory_exec(request):
                try:
                    runtime.queue_instruction(instruction, notify=False)
                except Exception:  # noqa: BLE001
                    pass
                return

    def _drain_internet_inbox(self, runtime_id: str) -> None:
        """Start queued internet operations while the shared runtime has capacity."""

        if self._runtime_registry is None:
            return
        runtime = self._runtime_registry.get(runtime_id)
        if runtime is None:
            return
        while instructions := runtime.drain_instructions(max_items=1):
            instruction = instructions[0]
            data_type, data = read_package(instruction.payload)
            if data_type is InternetAccessRuntime.PortDataType.UPDATE:
                self._apply_tool_update(runtime, data)
                continue
            if (
                data_type is not None
                and data_type is not InternetAccessRuntime.PortDataType.TOOL_EXEC
            ):
                raise NotImplementedError(
                    "Internet access runtime has no handler for port data type "
                    f"'{data_type.value}'."
                )
            request = instruction.payload
            if not isinstance(request, PortPackage):
                continue
            if not self._handle_internet_exec(request):
                try:
                    runtime.queue_instruction(instruction, notify=False)
                except Exception:  # noqa: BLE001
                    pass
                return

    def _drain_tool_inbox(self, runtime_id: str) -> None:
        """Start operations for tool packages queued on a shell execution runtime.

        Unlike an agent, this runtime serves many operations at once, so a package is
        started as soon as there is capacity rather than only when the runtime is idle.
        A package that cannot start yet goes back on the inbox *without* re-announcing
        itself — otherwise a refused start would spin. Retiring any operation frees
        capacity and announces the inbox again, which is what picks it up.
        """

        if self._runtime_registry is None:
            return
        runtime = self._runtime_registry.get(runtime_id)
        if runtime is None:
            return
        while instructions := runtime.drain_instructions(max_items=1):
            instruction = instructions[0]
            data_type, data = read_package(instruction.payload)
            if data_type is ShellExecutionRuntime.PortDataType.UPDATE:
                # An answer to something this runtime asked. Applying it to its own
                # controller is what unblocks the tool waiting on `await_response`;
                # nothing about it is work, so it never starts an operation.
                self._apply_tool_update(runtime, data)
                continue
            if (
                data_type is not None
                and data_type is not ShellExecutionRuntime.PortDataType.TOOL_EXEC
            ):
                raise NotImplementedError(
                    "Shell execution runtime has no handler for port data type "
                    f"'{data_type.value}'."
                )
            request = instruction.payload
            if not isinstance(request, PortPackage):
                continue
            if not self._handle_tool_exec(request):
                try:
                    runtime.queue_instruction(instruction, notify=False)
                except Exception:  # noqa: BLE001
                    pass
                return

    def _apply_tool_update(self, runtime: "RuntimeObject", data: dict) -> None:
        """Resolve one open request of the tool runtime from a reported update.

        The reporter names the request it answers, so this is a straight hand-off to
        the requester's own book. A report for a request nobody is holding is dropped:
        the asker has already given up, and inventing a response for it would be worse
        than saying nothing.
        """

        try:
            response = RequestResponse.from_dict(data)
        except Exception:  # noqa: BLE001
            return
        try:
            runtime.requests.respond(
                response.signature_id,
                response.content,
                final=response.closes_request,
                success=bool(response.content.get("ok", True)),
                reporter_signature_id=response.reporter_signature_id,
            )
        except Exception:  # noqa: BLE001
            return

    def _tool_operation_concurrency_class(
        self,
        operation: ShellExecutionPayload,
    ) -> str:
        """Return explicit opt-in concurrency metadata for one tool operation."""

        request = operation.request
        payload = request.payload if isinstance(request, PortPackage) else None
        definition = (
            self._exec_tools.get_definition(payload.tool_name)
            if isinstance(payload, ToolExec) and self._exec_tools is not None
            else None
        )
        return definition.concurrency_class if definition is not None else "exclusive"

    def _session_runtime(self, session_id: str, kind: str) -> RuntimeObject:
        """Return one persistent session runtime, creating it when necessary.

        Only `agent` is a session runtime now. The tool runtime belongs to the
        orchestrator -- see `_ensure_tool_runtime`.
        """

        if kind != "agent":
            raise ValueError(f"A session hosts no runtime of kind {kind!r}.")
        session = self._ensure_session_runtimes(session_id)
        runtime_id = session.main_runtime_id
        runtime = (
            self._runtime_registry.get(runtime_id)
            if self._runtime_registry is not None and runtime_id is not None
            else None
        )
        if runtime is None:
            raise RuntimeError(f"Session {kind} runtime is unavailable: {session_id}")
        return runtime

    def _wake_runtime(self, runtime_id: str) -> None:
        """Start a drain-only turn for a runtime holding queued inbox work.

        Called by the runtime itself when it has instructions and no worker to apply
        them — either queued while idle, or queued just as its last operation retired.
        The turn carries no message of its own; it exists to drain the inbox and let
        the agent respond to what it finds.

        A rejected start is not an error: it means an operation is already running,
        and that operation drains the same inbox at its next safe checkpoint.
        """

        if self._runtime_registry is None or self._ctx is None:
            return
        runtime = self._runtime_registry.get(runtime_id)
        if runtime is None:
            return
        snapshot = runtime.check_status()
        if not snapshot.pending_instructions or snapshot.active_operations:
            return
        session_id = snapshot.session_id
        request = build_workflow_package(
            InboundDataType.RUN_MESSAGE,
            RunMessage(content="", origin="runtime"),
            source=Source.ORCHESTRATOR,
            signature=new_message_id("sig_wake"),
            session_id=session_id,
        )
        try:
            agent = self._ctx.session_service.get_agent(session_id, runtime_id)
        except Exception:  # noqa: BLE001
            return
        # Started off-thread with a real admission timeout. The caller is often the
        # worker that just finished, and its resource claim can still be settling —
        # with the default non-blocking admission the wake would be refused and the
        # queued work stranded, since nothing retries it.
        threading.Thread(
            target=self._start_wake_turn,
            args=(runtime, request, session_id, agent.adapter_type),
            name=f"aiix-agent-wake-start-{session_id}",
            daemon=True,
        ).start()

    def _start_wake_turn(
        self,
        runtime: "RuntimeObject",
        request: PortPackage,
        session_id: str,
        adapter_type: str,
    ) -> None:
        """Admit and start one drain-only turn, retrying briefly for capacity.

        Nothing else retries a wake. A momentary resource claim — typically the turn
        that just finished, still settling — would otherwise leave the queued work
        undrained until some unrelated turn happened to run. Giving up is only correct
        once another operation is running, because that operation drains the same inbox.
        """

        for attempt in range(5):
            if self._start_wake_operation(runtime, request, session_id, adapter_type):
                return
            if runtime.check_status().active_operations:
                return
            time.sleep(0.1 * (attempt + 1))

    def _start_wake_operation(
        self,
        runtime: "RuntimeObject",
        request: PortPackage,
        session_id: str,
        adapter_type: str,
    ) -> bool:
        """Attempt one admission for a drain-only turn."""

        return bool(
            runtime.start_operation(
                RuntimeOperationKey(
                    source_runtime_id="orchestrator",
                    signature=request.signature or new_message_id("turn"),
                ),
                AgentTurnPayload(
                    request=request,
                    session_id=session_id,
                    content=None,
                    # Not user input: this turn exists to drain the inbox. The origin
                    # also keeps first-message triage from running against a message
                    # that does not exist.
                    origin="runtime",
                ),
                on_result=lambda _result: None,
                # A failed wake turn must not vanish: the work it was meant to drain
                # stays queued, and silence would leave that unexplained.
                on_error=lambda exc: self._reject(
                    request,
                    f"Runtime wake turn failed: {exc}",
                    code="REQUEST_FAILED",
                ),
                thread_name=f"aiix-agent-wake-{session_id}",
                resource_claims=(RuntimeResourceClaim("provider", adapter_type),),
                admission_timeout=1.0,
            )
        )

    # -- Run control ------------------------------------------------------------

    def _submit_background_result(self, result: BackgroundResult) -> bool:
        """Send a background result with the agent receiver's `UPDATE` data type.

        Nothing in the transport promises a response to a request. This is simply an
        update naming the signature it concerns; the agent decides what an update about
        finished work means, and closes the request itself. Sending is also what wakes
        an idle agent: the runtime reports that it holds work with no worker to apply
        it, and starts a turn.
        """

        if self._runtime_registry is None or self._ctx is None:
            return False
        runtime = (
            self._runtime_registry.get(result.target_runtime_id)
            if result.target_runtime_id
            else None
        )
        if runtime is None and result.target_runtime_id is None:
            try:
                runtime = self._session_runtime(result.session_id, "agent")
            except Exception:  # noqa: BLE001
                return False
        if runtime is None:
            return False
        snapshot = runtime.check_status()
        if snapshot.session_id != result.session_id:
            return False
        if snapshot.runtime_kind == "agent":
            update_data_type = AgentRuntimeModule.PortDataType.UPDATE
        elif snapshot.runtime_kind == "subagent":
            if snapshot.active_operations == 0:
                return False
            update_data_type = SubagentRuntimeModule.PortDataType.UPDATE
        else:
            return False

        response = RequestResponse(
            signature_id=result.signature,
            # This is the last report for that request: the work is over.
            stage=RequestStage.CLOSE,
            # The reporter's key for the work, so the requester can name this job
            # inside the reporting runtime.
            reporter_signature_id=result.reporter_signature,
            content={"text": result.content, "success": result.success},
        )
        outcome = self.io.get_port(runtime.runtime_id).send(
            build_package(
                update_data_type,
                **response.to_dict(),
                # How the agent should treat it, and how to persist it. A finished
                # result is worth reasoning about, unlike a status report.
                type=AgentUpdateType.UPDATE.value,
                role="user",
                origin=result.origin,
                info_id=result.info_id,
            )
        )
        if outcome != PORT_ACCEPTED:
            # A closed runtime or a full inbox. The durable record of the work stays on
            # disk either way; nothing here should damage the reporting runtime.
            return False
        if result.origin == "tool" and result.info_id.startswith(
            "info_job_completion_"
        ):
            job_signature = result.reporter_signature or result.signature
            self._publish(
                build_workflow_package(
                    FrontendDataType.SHELL_JOB_COMPLETED,
                    ShellJobCompleted(
                        signature=job_signature,
                        status="succeeded" if result.success else "failed",
                    ),
                    source=Source.ORCHESTRATOR,
                    signature=result.signature,
                    session_id=result.session_id,
                    final=False,
                )
            )
        return True

    def has_active_run(self, session_id: str | None) -> bool:
        """Return whether the session-lifetime agent runtime has active work."""

        if not session_id:
            return False
        try:
            runtime = self._session_runtime(session_id, "agent")
        except RuntimeError:
            return False
        return runtime.check_status().active_operations > 0

    def _handle_run_stop(self, request: PortPackage) -> None:
        """Interrupt the active run for one session.

        Serviced on the dispatch loop from the emergency plane, so it fires the run's
        `CancellationToken` while the run is still executing. The token both unwinds
        the run loop and lets any live shell subprocess be killed at once.
        """

        session_id = request.session_id
        if not session_id:
            self._reject(request, "A session_id is required to stop a run.")
            return

        agent_runtime = self._session_runtime(session_id, "agent")
        active_signature = _active_signature(agent_runtime)
        if active_signature is not None and self._runtime_router is not None:
            reply = self._runtime_router.route(
                RuntimeMessage(
                    message_type=RuntimeMessageType.CANCEL,
                    source_runtime_id=None,
                    target_runtime_id=agent_runtime.runtime_id,
                    session_id=session_id,
                    signature=request.signature or new_message_id("runtime_control"),
                    payload=RuntimeCancel(
                        reason="run interrupted",
                        terminate=False,
                    ),
                )
            )
        else:
            reply = None
        if reply is not None and reply.message_type is RuntimeMessageType.ACCEPTED:
            self._accept(
                request,
                "Run interrupt requested.",
                session_id=session_id,
                active_signature=active_signature,
            )
            return

        self._reject(request, "No active run exists for the requested session.")

    def _handle_run_message(self, request: PortPackage) -> None:
        """Route one conversation turn to a dedicated worker thread.

        `RUN_MESSAGE` is the hot path: it carries only `content` plus an existing
        `session_id`. The session — and its config — is created ahead of time via
        `SESSION_CREATE`, so this handler is a pure lookup-and-dispatch: it never
        merges config and never creates a session. A missing or unknown session is
        rejected.
        """

        content = getattr(request.payload, "content", None)
        if not isinstance(content, str) or not content.strip():
            self._reject(request, "Field 'content' must be a non-empty string.")
            return

        session_id = request.session_id
        if not session_id:
            self._reject(request, "A session_id is required; create the session first.")
            return

        with self._lock:
            direct_tool_call_active = session_id in self._active_command_tool_calls
        if direct_tool_call_active:
            self._reply(
                request,
                FrontendDataType.ACCEPTED,
                Accepted(
                    request_type=request.data_type.value,
                    summary="The session is busy with an active run.",
                    status="busy",
                ),
                session_id=session_id,
                # A refusal is the whole answer; nothing follows it.
                final=True,
            )
            return

        role = str(getattr(request.payload, "role", "user") or "user")
        origin = str(getattr(request.payload, "origin", "user") or "user")
        info_id = getattr(request.payload, "info_id", None)
        if request.source is Source.FRONTEND:
            role = "user"
            origin = "user"
            info_id = None
        elif request.source not in {Source.SUBAGENT, Source.AGENT_RUNTIME}:
            self._reject(request, "Unsupported run-message source.")
            return
        if role not in {"agent", "user"}:
            self._reject(request, "Run-message role must be 'agent' or 'user'.")
            return

        # Resolve the pre-created session; an unknown one is a client error.
        try:
            self._ensure_session_runtimes(session_id)
        except (SessionConfigurationError, RuntimeError) as exc:
            self._reject(request, str(exc), code="REQUEST_FAILED")
            return

        runtime = self._session_runtime(session_id, "agent")
        if runtime.check_status().active_operations:
            def emit_queued() -> None:
                """Emit the handshake before the worker can apply the instruction."""

                self._accept(request, "Instruction accepted.", session_id=session_id)
                self._reply(
                    request,
                    FrontendDataType.AGENT_INSTRUCTION,
                    AgentInstruction(status="queued", runtime_id=runtime.runtime_id),
                    session_id=session_id,
                )

            signature = request.signature or new_message_id("instruction")
            outcome = self.io.get_port(runtime.runtime_id).send(
                build_package(
                    AgentRuntimeModule.PortDataType.SESSION_INPUT,
                    signature=signature,
                    content=content,
                    role=role,
                    origin=origin,
                    info_id=info_id,
                    request=request,
                ),
                on_queued=emit_queued,
            )
            if outcome == PORT_ACCEPTED:
                return
            # The inbox accepts whether the runtime is idle or busy, so a rejection
            # here is a real refusal — a full mailbox or a closed runtime — not the
            # handoff race this branch used to work around. If the turn ends before
            # the instruction is applied, the runtime wakes itself (`_wake_runtime`).
            self._reject(request, _port_send_message(outcome))
            return

        key = RuntimeOperationKey(
            source_runtime_id="frontend",
            signature=request.signature or new_message_id("turn"),
        )
        agent = self._ctx.session_service.get_agent(session_id, runtime.runtime_id)
        started = runtime.start_operation(
            key,
            AgentTurnPayload(
                request=request,
                session_id=session_id,
                content=content,
                role=role,
                origin=origin,
                info_id=(str(info_id) if isinstance(info_id, str) and info_id else None),
            ),
            on_result=lambda _result: None,
            on_error=lambda exc: self._reject(
                request,
                str(exc),
                code="REQUEST_FAILED",
            ),
            thread_name=f"aiix-agent-{session_id}",
            before_start=lambda: self._accept(
                request,
                "Run accepted.",
                session_id=session_id,
            ),
            resource_claims=(
                RuntimeResourceClaim("provider", agent.adapter_type),
            ),
        )
        if not started:
            self._reject(
                request,
                started.message,
                code=("RUNTIME_OVERLOADED" if started.retryable else "BUSY"),
            )

    def _handle_run_compact(self, request: PortPackage) -> None:
        """Compact the session main agent's context on request, between turns.

        Compaction is an operation on the session's agent runtime, so it waits for
        nothing and never overlaps a turn: a busy agent answers `busy`, final, and
        the user retries once the turn ends.
        """

        session_id = request.session_id
        if not session_id:
            self._reject(request, "A session_id is required; create the session first.")
            return
        try:
            self._ensure_session_runtimes(session_id)
        except (SessionConfigurationError, RuntimeError) as exc:
            self._reject(request, str(exc), code="REQUEST_FAILED")
            return
        runtime = self._session_runtime(session_id, "agent")
        with self._lock:
            direct_tool_call_active = session_id in self._active_command_tool_calls
        if direct_tool_call_active or runtime.check_status().active_operations:
            self._reply(
                request,
                FrontendDataType.ACCEPTED,
                Accepted(
                    request_type=request.data_type.value,
                    summary="The session is busy with an active run.",
                    status="busy",
                ),
                session_id=session_id,
                final=True,
            )
            return
        agent = self._ctx.session_service.get_agent(session_id, runtime.runtime_id)
        started = runtime.start_operation(
            RuntimeOperationKey(
                source_runtime_id="frontend",
                signature=request.signature or new_message_id("compact"),
            ),
            AgentTurnPayload(
                request=request,
                session_id=session_id,
                content=None,
                origin="user",
                mode="compact",
            ),
            on_result=lambda _result: None,
            on_error=lambda exc: self._reject(request, str(exc), code="REQUEST_FAILED"),
            thread_name=f"aiix-agent-compact-{session_id}",
            before_start=lambda: self._accept(
                request, "Compaction accepted.", session_id=session_id
            ),
            resource_claims=(RuntimeResourceClaim("provider", agent.adapter_type),),
        )
        if not started:
            self._reject(
                request,
                started.message,
                code=("RUNTIME_OVERLOADED" if started.retryable else "BUSY"),
            )

    def _handle_tool_exec(self, request: PortPackage) -> bool:
        """Start one signed tool request on the session's Shell Execution Runtime.

        Returns whether the operation started. A refusal here is capacity, not
        failure — the caller puts the package back so it starts when room frees.
        """

        payload = request.payload
        if not isinstance(payload, ToolExec) or not request.session_id:
            return True
        if not payload.source_runtime_id or not payload.signature:
            return True
        self._ensure_session_runtimes(request.session_id)
        tool_runtime = self._ensure_tool_runtime()
        source_runtime_id = payload.source_runtime_id
        refusal = self._tool_group_refusal(request.session_id, payload)
        if refusal is not None:
            self._deliver_runtime_response(
                tool_runtime.runtime_id,
                source_runtime_id,
                request.session_id,
                payload.signature,
                ToolResult(
                    tool_name=payload.tool_name or "tool",
                    success=False,
                    error=refusal,
                ),
            )
            return True
        key = RuntimeOperationKey(
            source_runtime_id=source_runtime_id,
            signature=payload.signature,
        )
        started = tool_runtime.start_operation(
            key,
            ShellExecutionPayload(request=request),
            on_result=lambda result: self._deliver_runtime_response(
                tool_runtime.runtime_id,
                source_runtime_id,
                request.session_id or "",
                payload.signature,
                result,
            ),
            on_error=lambda exc: self._deliver_runtime_response(
                tool_runtime.runtime_id,
                source_runtime_id,
                request.session_id or "",
                payload.signature,
                ToolResult(
                    tool_name=payload.tool_name or "tool",
                    success=False,
                    error=str(exc),
                ),
            ),
            thread_name=f"aiix-tool-{payload.tool_name}",
            resource_claims=(
                RuntimeResourceClaim("shell_execution", request.session_id),
                RuntimeResourceClaim("tool", payload.tool_name or "unknown"),
            ),
            # The session this *work* belongs to, not the runtime's own. They are the
            # same today and will not be once the tool runtime is shared across
            # sessions (`D7`); stating it here keeps per-session admission accounting
            # attached to the requester either way.
            session_id=request.session_id,
        )
        if not started:
            # Retryable means the runtime is simply full: hold the package and start it
            # when capacity frees, rather than failing a tool call that could still run.
            if started.retryable:
                return False
            self._deliver_runtime_response(
                tool_runtime.runtime_id,
                source_runtime_id,
                request.session_id or "",
                payload.signature,
                ToolResult(
                    tool_name=payload.tool_name or "tool",
                    success=False,
                    error=started.message,
                ),
            )
            return True
        # Admission by the target is the handshake. It leaves the request open: only a
        # `close` report ends it. Best-effort, because a fast operation can already have
        # responded by the time we get here.
        source_runtime = self._runtime_registry.get(source_runtime_id)
        if source_runtime is not None:
            try:
                source_runtime.requests.mark_accepted(payload.signature)
            except (KeyError, RuntimeError):
                pass
        return True

    def _handle_memory_exec(self, request: PortPackage) -> bool:
        """Admit one memory tool call from a session's main agent only."""

        payload = request.payload
        if not isinstance(payload, ToolExec) or not request.session_id:
            return True
        if not payload.source_runtime_id or not payload.signature:
            return True
        memory_runtime = self._ensure_memory_runtime()
        try:
            source_agent = self._ctx.session_service.get_agent(
                request.session_id,
                payload.source_runtime_id,
            )
        except Exception:  # noqa: BLE001
            source_agent = None
        if (
            source_agent is None or source_agent.parent_runtime_id is not None
            or not source_agent.config.get("enable_memory", True)
            or not self._area_grants_group(request.session_id, payload.source_runtime_id, "memory")
            or self._memory_tools.get_definition(payload.tool_name) is None
        ):
            self._deliver_runtime_response(
                memory_runtime.runtime_id,
                payload.source_runtime_id,
                request.session_id,
                payload.signature,
                ToolResult(
                    tool_name=payload.tool_name or "memory_tool",
                    success=False,
                    error="Memory tools are available only to a session's main agent.",
                ),
            )
            return True
        key = RuntimeOperationKey(
            source_runtime_id=payload.source_runtime_id,
            signature=payload.signature,
        )
        started = memory_runtime.start_operation(
            key,
            MemoryPayload(request=request),
            on_result=lambda result: self._deliver_runtime_response(
                memory_runtime.runtime_id,
                payload.source_runtime_id,
                request.session_id or "",
                payload.signature,
                result,
            ),
            on_error=lambda exc: self._deliver_runtime_response(
                memory_runtime.runtime_id,
                payload.source_runtime_id,
                request.session_id or "",
                payload.signature,
                ToolResult(
                    tool_name=payload.tool_name or "memory_tool",
                    success=False,
                    error=str(exc),
                ),
            ),
            thread_name=f"aiix-memory-{payload.tool_name}",
            session_id=request.session_id,
        )
        if not started:
            if started.retryable:
                return False
            self._deliver_runtime_response(
                memory_runtime.runtime_id,
                payload.source_runtime_id,
                request.session_id,
                payload.signature,
                ToolResult(
                    tool_name=payload.tool_name or "memory_tool",
                    success=False,
                    error=started.message,
                ),
            )
            return True
        source_runtime = self._runtime_registry.get(payload.source_runtime_id)
        if source_runtime is not None:
            try:
                source_runtime.requests.mark_accepted(payload.signature)
            except (KeyError, RuntimeError):
                pass
        return True

    def _source_agent_area(self, session_id: str, runtime_id: str) -> AgentArea | None:
        """Resolve the persisted working area of the agent that sent a tool call."""

        if self._ctx is None:
            return None
        try:
            agent = self._ctx.session_service.get_agent(session_id, runtime_id)
            return self._ctx.area_registry.get_area(agent.agent_area)
        except Exception:  # noqa: BLE001
            return None

    def _area_grants_group(self, session_id: str, runtime_id: str, group: str) -> bool:
        """Whether the sender's persisted area opts into one tool group."""

        area = self._source_agent_area(session_id, runtime_id)
        return area is not None and group in area.tool_groups

    def _tool_group_refusal(self, session_id: str, payload: ToolExec) -> str | None:
        """Refuse a grouped tool the sending agent's area was never given.

        The agent already refuses tools it did not advertise; this is the server-side
        re-check, so a forged package from another agent cannot reach a module's
        tools. `local` tools are every area's, and a direct call is the user's own
        request, made as the main agent.
        """

        if self._exec_tools is None or payload.command_call_id:
            return None
        definition = self._exec_tools.get_definition(payload.tool_name)
        area = self._source_agent_area(session_id, payload.source_runtime_id)
        if payload.tool_name == SHELL_TOOL_NAME:
            session = self._ctx.session_service.get_session(session_id)
            if session.main_runtime_id == payload.source_runtime_id:
                return "Delegate shell commands to a local subagent."
        if area and payload.tool_name in area.exclude_tools:
            return f"Tool {payload.tool_name} is excluded from {area.name}."
        if definition is None or definition.tool_group == "local":
            return None
        if self._area_grants_group(
            session_id, payload.source_runtime_id, definition.tool_group
        ):
            return None
        return (
            f"Tool '{payload.tool_name}' belongs to tool group "
            f"'{definition.tool_group}', which the calling agent's area does not have."
        )

    def _handle_internet_exec(self, request: PortPackage) -> bool:
        """Admit one internet tool call only for the quarantined research area."""

        payload = request.payload
        if not isinstance(payload, ToolExec) or not request.session_id:
            return True
        if not payload.source_runtime_id or not payload.signature:
            return True
        if not self._area_grants_group(
            request.session_id, payload.source_runtime_id, INTERNET_TOOL_GROUP
        ):
            self._deliver_runtime_response(
                self._ensure_internet_runtime().runtime_id,
                payload.source_runtime_id,
                request.session_id,
                payload.signature,
                ToolResult(
                    tool_name=payload.tool_name or "internet_tool",
                    success=False,
                    error=(
                        "Internet tools are restricted to the internet_researcher "
                        "subagent area."
                    ),
                ),
            )
            return True
        internet_runtime = self._ensure_internet_runtime()
        key = RuntimeOperationKey(
            source_runtime_id=payload.source_runtime_id,
            signature=payload.signature,
        )
        claims = [
            RuntimeResourceClaim("internet_session", request.session_id),
        ]
        origin = self._internet_origin(payload)
        if origin is not None:
            claims.append(RuntimeResourceClaim("internet_origin", origin))
        started = internet_runtime.start_operation(
            key,
            InternetAccessPayload(request=request),
            on_result=lambda result: self._deliver_runtime_response(
                internet_runtime.runtime_id,
                payload.source_runtime_id,
                request.session_id or "",
                payload.signature,
                result,
            ),
            on_error=lambda exc: self._deliver_runtime_response(
                internet_runtime.runtime_id,
                payload.source_runtime_id,
                request.session_id or "",
                payload.signature,
                ToolResult(
                    tool_name=payload.tool_name or "internet_tool",
                    success=False,
                    error=str(exc),
                ),
            ),
            thread_name=f"aiix-internet-{payload.tool_name}",
            resource_claims=tuple(claims),
            session_id=request.session_id,
        )
        if not started:
            if started.retryable:
                return False
            self._deliver_runtime_response(
                internet_runtime.runtime_id,
                payload.source_runtime_id,
                request.session_id,
                payload.signature,
                ToolResult(
                    tool_name=payload.tool_name or "internet_tool",
                    success=False,
                    error=started.message,
                ),
            )
            return True
        source_runtime = self._runtime_registry.get(payload.source_runtime_id)
        if source_runtime is not None:
            try:
                source_runtime.requests.mark_accepted(payload.signature)
            except (KeyError, RuntimeError):
                pass
        return True

    @staticmethod
    def _internet_origin(payload: ToolExec) -> str | None:
        if payload.tool_name == "web_search":
            return "api.search.brave.com"
        if payload.tool_name != "web_fetch":
            return None
        raw_url = payload.arguments.get("url")
        if not isinstance(raw_url, str):
            return "invalid"
        try:
            return str(urlsplit(raw_url).hostname or "invalid").lower()
        except ValueError:
            return "invalid"

    def _deliver_runtime_response(
        self,
        delivering_runtime_id: str,
        source_runtime_id: str,
        session_id: str,
        signature: str,
        result: ToolResult,
    ) -> bool:
        """Route a transient signed response through the runtime control plane.

        A response that cannot be routed **cancels the request it answers**. The
        requester is blocked in `await_response`, so a dropped reply is not a lost
        message but an unbounded wait: this exact path once hung the suite, and it took
        a thread dump to see, because the failure was a `False` nobody read.
        Cancellation raises there instead, which is a bad outcome rather than no
        outcome.
        """

        if self._runtime_router is None:
            self._abandon_request(source_runtime_id, signature)
            return False
        reply = self._runtime_router.route(
            RuntimeMessage(
                message_type=RuntimeMessageType.RESULT,
                source_runtime_id=delivering_runtime_id,
                target_runtime_id=source_runtime_id,
                session_id=session_id,
                signature=signature,
                payload=RuntimeResult(result, success=result.success),
            )
        )
        if reply.message_type is RuntimeMessageType.ACCEPTED:
            return True
        self._abandon_request(source_runtime_id, signature)
        return False

    def _abandon_request(self, source_runtime_id: str, signature: str) -> None:
        """Unblock a requester whose response could not be delivered.

        Best-effort by design: the requester may be gone, which is the one case where
        nobody is waiting and there is nothing to unblock.
        """

        if self._runtime_registry is None:
            return
        source = self._runtime_registry.get(source_runtime_id)
        if source is None:
            return
        try:
            source.requests.cancel(signature)
        except Exception:  # noqa: BLE001
            pass

    def _execute_shell_runtime_operation(
        self,
        runtime_context: RuntimeOperationContext,
        operation: ShellExecutionPayload,
    ) -> ToolResult:
        """Execute one operation inside the persistent Shell Execution Runtime."""

        request = operation.request
        payload = request.payload
        if not isinstance(payload, ToolExec):
            return ToolResult(tool_name="tool", success=False, error="Invalid tool request.")

        session_id = request.session_id or ""
        turn_signature = str(request.data.get("turn_signature") or "")
        frontend_signature = request.data.get("frontend_signature")
        frontend_signature = (
            str(frontend_signature) if isinstance(frontend_signature, str) else None
        )

        # A fresh sink bound to the parent request correlates stream chunks (and any
        # nested subagent events) back to the originating run.
        sink = GatewayEventSink(frontend_signature, publish=self._publish)
        session_config: dict[str, object] | None = None
        try:
            session_config = self._ctx.session_service.get_agent_config(
                session_id,
                payload.source_runtime_id,
            )
        except Exception:  # noqa: BLE001
            session_config = None

        session_workspace: str | None = None
        try:
            session_workspace = self._ctx.session_service.get_session(session_id).workspace
        except Exception:  # noqa: BLE001
            session_workspace = None
        refusal = self._shell_guard_refusal(
            session_id, payload, session_workspace or ""
        )
        if refusal is not None:
            return ToolResult(
                tool_name=payload.tool_name or "tool",
                success=False,
                error=refusal,
            )

        exec_ref = ToolExecRequest(
            tool_name=payload.tool_name,
            source_runtime_id=payload.source_runtime_id,
            signature=payload.signature,
            arguments=payload.arguments,
            session_id=session_id,
            turn_signature=turn_signature,
            workspace=payload.workspace,
            stream_id=payload.stream_id,
            frontend_signature=frontend_signature,
        )
        context = ToolExecutionContext(
            signature=payload.signature,
            stream_id=payload.stream_id,
            emit_stream=lambda channel, content: sink.on_tool_stream(exec_ref, channel, content),
            event_sink=sink,
            session_id=session_id,
            turn_signature=turn_signature,
            workspace=payload.workspace or None,
            session_config=session_config,
            cancellation=runtime_context.cancellation,
            command_call_id=payload.command_call_id,
            frontend_signature=frontend_signature,
            runtime_id=runtime_context.runtime_id,
            source_runtime_id=runtime_context.key.source_runtime_id,
            # The tool runtime's own conduit. A tool that starts background work
            # routes through this, so it can reach a capability without ever naming
            # a session or holding a registry.
            conduit=runtime_context.conduit,
            # Its own request controller, so a tool that queries another runtime files
            # a request and awaits the answer instead of calling into that runtime.
            requests=runtime_context.requests,
            session_workspace=session_workspace,
        )
        try:
            return self._exec_tools.call(payload.tool_name, payload.arguments, context)
        except Exception as exc:  # noqa: BLE001
            return ToolResult(
                tool_name=payload.tool_name or "tool",
                success=False,
                error=str(exc),
            )

    def _shell_guard_refusal(
        self,
        session_id: str,
        payload: ToolExec,
        session_workspace: str,
    ) -> str | None:
        """Let the sender's module area vet a shell command before it runs.

        Core inspection roles and module areas have guards. A direct call is the user's own and
        is never vetted. The working directory is resolved as the shell tool resolves
        it: relative to the agent's workspace, which is the default.
        """

        if payload.tool_name != SHELL_TOOL_NAME or payload.command_call_id:
            return None
        area = self._source_agent_area(session_id, payload.source_runtime_id)
        if area is not None and area.name in {"code_reviewer", "explorer"}:
            from aiix.runtime.tool_policy import ShellCommandPolicy
            command = payload.arguments.get("command", "")
            if not isinstance(command, str) or not ShellCommandPolicy.permits_inspection(command):
                return f"Only read-only inspection commands are allowed for {area.name}."
        if area is None or area.module_id is None:
            return None
        arguments = payload.arguments if isinstance(payload.arguments, dict) else {}
        workspace = payload.workspace or session_workspace
        raw_directory = arguments.get("working_directory")
        directory = Path(
            str(raw_directory) if isinstance(raw_directory, str) and raw_directory.strip()
            else workspace or "."
        ).expanduser()
        if not directory.is_absolute() and workspace:
            directory = Path(workspace) / directory
        command = arguments.get("command")
        return self._ctx.module_manager.check_shell_command(
            ShellGuardContext(
                session_id=session_id,
                runtime_id=payload.source_runtime_id,
                area=area.name,
                command=command if isinstance(command, str) else "",
                working_directory=directory.resolve(),
                workspace=workspace,
                session_workspace=session_workspace,
            )
        )

    def _execute_memory_runtime_operation(
        self,
        runtime_context: RuntimeOperationContext,
        operation: MemoryPayload,
    ) -> ToolResult:
        """Execute one memory tool operation for a session's main agent."""

        request = operation.request
        payload = request.payload
        if not isinstance(payload, ToolExec):
            return ToolResult(
                tool_name="memory_tool",
                success=False,
                error="Invalid memory tool request.",
            )
        if self._memory_tools is None:
            return ToolResult(
                tool_name=payload.tool_name or "memory_tool",
                success=False,
                error="Memory is not available.",
            )
        context = ToolExecutionContext(
            signature=payload.signature,
            stream_id=payload.stream_id,
            session_id=request.session_id or "",
            turn_signature=str(request.data.get("turn_signature") or ""),
            workspace=payload.workspace or None,
            cancellation=runtime_context.cancellation,
            frontend_signature=None,
            runtime_id=runtime_context.runtime_id,
            source_runtime_id=runtime_context.key.source_runtime_id,
            conduit=runtime_context.conduit,
            requests=runtime_context.requests,
        )
        try:
            return self._memory_tools.call(
                payload.tool_name,
                payload.arguments,
                context,
            )
        except Exception as exc:  # noqa: BLE001
            return ToolResult(
                tool_name=payload.tool_name or "memory_tool",
                success=False,
                error=str(exc),
            )

    def _execute_internet_runtime_operation(
        self,
        runtime_context: RuntimeOperationContext,
        operation: InternetAccessPayload,
    ) -> ToolResult:
        """Execute one quarantined operation without an outbound event sink."""

        request = operation.request
        payload = request.payload
        if not isinstance(payload, ToolExec):
            return ToolResult(
                tool_name="internet_tool",
                success=False,
                error="Invalid internet tool request.",
            )
        if self._internet_tools is None or not self._ctx.internet_access.policy.enabled:
            return ToolResult(
                tool_name=payload.tool_name or "internet_tool",
                success=False,
                error="Internet access is disabled by workspace policy.",
            )
        context = ToolExecutionContext(
            signature=payload.signature,
            stream_id=payload.stream_id,
            session_id=request.session_id or "",
            turn_signature=str(request.data.get("turn_signature") or ""),
            workspace=payload.workspace or None,
            cancellation=runtime_context.cancellation,
            frontend_signature=None,
            runtime_id=runtime_context.runtime_id,
            source_runtime_id=runtime_context.key.source_runtime_id,
            conduit=runtime_context.conduit,
            requests=runtime_context.requests,
        )
        try:
            return self._internet_tools.call(
                payload.tool_name,
                payload.arguments,
                context,
            )
        except Exception as exc:  # noqa: BLE001
            return ToolResult(
                tool_name=payload.tool_name or "internet_tool",
                success=False,
                error=str(exc),
            )


def _runtime_state(state: RuntimeSnapshot | RuntimeRecord) -> RuntimeState:
    """Translate internal lifecycle state into the typed frontend projection."""

    return RuntimeState(
        runtime_id=state.runtime_id,
        runtime_kind=state.runtime_kind,
        session_id=state.session_id,
        parent_runtime_id=state.parent_runtime_id,
        signature=state.signature,
        status=runtime_summary_status(state.status, state.end_reason),
        created_at=state.created_at,
        updated_at=state.updated_at,
        worker_alive=(
            state.worker_alive if isinstance(state, RuntimeSnapshot) else None
        ),
        active_operations=(
            state.active_operations if isinstance(state, RuntimeSnapshot) else 0
        ),
        pending_instructions=(
            state.pending_instructions if isinstance(state, RuntimeSnapshot) else 0
        ),
        pending_requests=(
            state.pending_requests if isinstance(state, RuntimeSnapshot) else 0
        ),
    )


def _port_send_message(outcome: str) -> str:
    """Turn one port admission outcome into a stable frontend error.

    Admission is not an outcome of the work, so these all mean "it was never taken",
    never "it failed". `unknown_data` is a bug in the sender rather than a condition
    the user can act on, which is why it does not get a friendlier phrasing.
    """

    return {
        PORT_INVALID_TARGET: "Runtime is unavailable.",
        PORT_REJECTED: "Runtime inbox is full.",
        PORT_UNKNOWN_DATA: "Runtime request was malformed.",
    }.get(outcome, "Runtime request was rejected.")


def _runtime_route_message(reply) -> str:
    """Extract a stable frontend error from one internal routing reply."""

    if reply is None:
        return "Runtime router is unavailable."
    message = getattr(reply.payload, "message", None)
    return str(message or "Runtime request was rejected.")


def _last_turn_status(agent) -> str | None:
    """Return the latest persisted conversation outcome, if one exists."""

    status = agent.metadata.get("conversation_status", {})
    if not isinstance(status, dict):
        return None
    value = status.get("last_turn_status")
    return str(value) if isinstance(value, str) and value else None


def _active_signature(runtime: RuntimeObject) -> str | None:
    """Return the signature of the runtime's active turn."""

    keys = runtime.active_operation_keys()
    return keys[0].signature if keys else None


def _is_visible_chat_message(message) -> bool:
    """Return whether a persisted model message belongs in frontend chat history."""

    return (
        message.role == "user"
        and message.origin in {"user", "user_rejection"}
    ) or (
        message.role == "agent"
        and message.origin == "agent"
        and not message.tool_calls
    )
