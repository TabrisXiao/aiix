"""The always-on orchestration layer for aiix.

The orchestrator is the communication center between a frontend and the agent
runtime. It reads every inbound `Event` from one `EventBus` (emergency plane first,
then input) and pushes every reply back onto the same bus's output plane. It hosts
the session, memory, and secret services and owns turn concurrency,
interruption, and tool execution.

Concurrency model
-----------------
- **One dispatch loop.** `run_forever` reads events sequentially and returns each to
  a handler quickly. Fast requests are serviced inline; long operations are handed
  to session-lifetime runtime wrappers owned by the runtime registry.
- **One active agent turn per session.** A second `RUN_MESSAGE` becomes an ordered
  instruction for the active Agent Runtime and is applied at a safe checkpoint.
- **Full tool inversion.** An Agent Runtime emits a signed `TOOL_EXEC` request and
  waits for its transient response. The dispatch loop routes the request to the
  session's persistent Standby Tool Runtime, whose wrapper owns operation workers,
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
from typing import TYPE_CHECKING, Callable

from aiix.config.session_config import SessionConfigurationError
from aiix.domain.models import (
    PER_REQUEST_RUNTIME_KINDS,
    SESSION_HOST_RUNTIME_KINDS,
    RuntimeRecord,
)
from aiix.domain.protocol import new_message_id
from aiix.orchestration.event_bus import EventBus
from aiix.orchestration.event_contract import (
    Accepted,
    AgentInstruction,
    BackendStatus,
    Busy,
    Error,
    Event,
    EventType,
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
    SecretStatus,
    SessionCatalog,
    SessionConfigUpdate,
    SessionResume,
    SessionResumed,
    SessionStatus,
    SessionUpdated,
    Source,
    ToolExec,
    ToolConfirm,
    WorkspaceStatus,
)
from aiix.orchestration.event_sink import GatewayEventSink
from aiix.orchestration.tool_confirmation import ToolConfirmationBroker
from aiix.orchestration.activity_recorder import ActivityRecorder
from aiix.orchestration.ports import (
    PORT_ACCEPTED,
    OrchestratorIO,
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
    StandbyToolModule,
    StandbyToolPayload,
)
from aiix.runtime.agent import AgentRuntime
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
    RuntimeInstructionSend,
    RuntimeMessage,
    RuntimeMessageType,
    RuntimeResult,
    RuntimeRouter,
)
from aiix.runtime.tool_gateway import ToolExecRequest
from aiix.runtime.tool_registry import ToolExecutionContext, ToolRegistry, ToolResult
from aiix.security.secret_store import DEFAULT_SECRET_NAME, load_secret_from_environment
from aiix.unit import AiixUnit

if TYPE_CHECKING:
    from aiix.bootstrap import ApplicationContext


class RuntimeToolGateway:
    """Route signed tool requests to a standby tool runtime through a port.

    The runtime calls `execute`; this gateway sends a `tool_exec` package to whichever
    standby tool runtime the orchestrator supplies, then waits on the source
    RuntimeObject's transient request controller. The orchestrator only routes the
    response; no global pending response registry exists.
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
        request = Event(
            type=EventType.TOOL_EXEC,
            source=Source.AGENT_RUNTIME,
            payload=ToolExec(
                signature=signature,
                tool_name=exec_request.tool_name,
                arguments=exec_request.arguments,
                source_runtime_id=source_runtime_id,
                workspace=exec_request.workspace,
                stream_id=exec_request.stream_id,
            ),
            request_id=exec_request.request_id,
            session_id=exec_request.session_id,
            turn_signature=exec_request.turn_signature,
        )
        try:
            # A runtime reaches another through a port, never the bus. `get_any_port`
            # names the capability rather than an instance, so the orchestrator decides
            # which standby tool runtime serves it — and creates one if none exists.
            # The conduit came from the caller's own operation context, bound to its
            # identity: `source_runtime_id` labels the request but does not route it.
            if conduit is None:
                raise RuntimeError(
                    f"Runtime holds no port conduit and cannot route: {source_runtime_id}"
                )
            port = conduit.get_any_port("standby_tool")
            if port is None:
                raise RuntimeError("No standby tool runtime is available.")
            # Remember who this went to: a later change to the same request has to
            # reach the same runtime, and reports never carry a routing identifier.
            source_runtime.requests.mark_dispatched(signature, port.target_id)
            outcome = port.send(
                build_package("tool_exec", signature=signature, request=request)
            )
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
        self._workspace: Workspace | None = None
        self._activity_recorder: "ActivityRecorder | None" = None
        self.io = OrchestratorIO(
            resolve=self._resolve_port_target,
            find_by_kind=self._find_runtime_by_kind,
            observe=self._observe_port_send,
        )
        self._runtime_registry: RuntimeRegistry | None = None
        # How each per-request runtime kind is minted. Registered during workspace
        # composition; empty until then, which is why a port to one is None before it.
        self._runtime_factories: dict[
            str, Callable[[str, str], "RuntimeObject | None"]
        ] = {}
        self._runtime_router: RuntimeRouter | None = None
        self._confirmation_broker: ToolConfirmationBroker | None = None
        self._runtime_subscription_remove: Callable[[], None] | None = None
        self._runtime_watch_all: set[str] = set()
        self._runtime_watches: dict[str, set[str]] = {}
        self._stop_requested = False
        self._active_command_tool_calls: set[str] = set()
        self._lock = threading.Lock()
        # When `core.stream_activity` is on, every inbound event is echoed onto the
        # output plane so a frontend can trace the workflow. Set at workspace init.
        self._stream_activity = False
        self.start()

    @property
    def workspace(self) -> Workspace | None:
        """Return the established workspace, or None before initialization."""

        return self._workspace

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
            tool_request = Event(
                type=EventType.TOOL_EXEC,
                source=Source.FRONTEND,
                payload=ToolExec(
                    signature=signature,
                    tool_name=tool_name,
                    arguments=dict(arguments),
                    source_runtime_id=source_runtime.runtime_id,
                    workspace=agent.workspace,
                    command_call_id=record.command_call_id,
                ),
                request_id=record.command_call_id,
                session_id=session_id,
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
                port = conduit.get_any_port("standby_tool")
                if port is None:
                    raise RuntimeError("No standby tool runtime is available.")
                source_runtime.requests.mark_dispatched(signature, port.target_id)
                outcome = port.send(
                    build_package(
                        "tool_exec",
                        signature=signature,
                        request=tool_request,
                    )
                )
                if outcome != PORT_ACCEPTED:
                    raise RuntimeError(f"Tool request was not accepted: {outcome}")
                result = source_runtime.requests.await_response(signature)
                if not isinstance(result, ToolResult):
                    raise RuntimeError("Standby Tool Runtime returned an invalid response.")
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

    def handle(self, event: Event) -> None:
        """Dispatch one inbound event, converting failures into error signals.

        With `stream_activity` on, the event is first echoed onto the output plane
        (before dispatch, so the echo always precedes its own replies) — this is the
        activity trace a frontend renders. `WORKSPACE_INIT` is never echoed: the flag
        is only known after it is handled.
        """

        if self._stream_activity:
            self._bus.emit(event)
        try:
            self._dispatch(event)
        except Exception as exc:  # noqa: BLE001
            self._reject(event, str(exc), code="REQUEST_FAILED")

    def shutdown(self) -> None:
        """Cancel in-flight runtime operations and join their workers."""

        if self._confirmation_broker is not None:
            self._confirmation_broker.cancel_all("Orchestrator is shutting down.")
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

    def _dispatch(self, event: Event) -> None:
        """Route one event to its handler based on the contract type."""

        if event.type is EventType.WORKSPACE_INIT:
            self._handle_workspace_init(event)
            return
        if event.type is EventType.STATUS_CHECK:
            self._handle_status_check(event)
            return

        if self._ctx is None:
            self._reject(
                event,
                "The workspace is not initialized; send request.workspace.init first.",
                code="NOT_INITIALIZED",
            )
            return

        handlers = {
            EventType.SESSION_CREATE: self._handle_session_create,
            EventType.SESSION_LIST: self._handle_session_list,
            EventType.SESSION_RESUME: self._handle_session_resume,
            EventType.SESSION_CONFIG_UPDATE: self._handle_session_config_update,
            EventType.RUN_MESSAGE: self._handle_run_message,
            EventType.RUN_STOP: self._handle_run_stop,
            EventType.SESSION_STOP: self._handle_session_stop,
            EventType.SECRET_SET: self._handle_secret_set,
            EventType.SECRET_STATUS_REQUEST: self._handle_secret_status,
            EventType.TOOL_CONFIRM: self._handle_tool_confirm,
            EventType.RUNTIME_LIST: self._handle_runtime_list,
            EventType.RUNTIME_STATUS_REQUEST: self._handle_runtime_status,
            EventType.RUNTIME_CANCEL: self._handle_runtime_cancel,
            EventType.RUNTIME_INSTRUCTION: self._handle_runtime_instruction,
            EventType.RUNTIME_SUBSCRIBE: self._handle_runtime_subscribe,
        }
        handler = handlers.get(event.type)
        if handler is None:
            self._reject(
                event,
                f"Request type '{event.type.value}' is not implemented yet.",
                code="NOT_IMPLEMENTED",
            )
            return
        handler(event)

    # -- Emit helpers -----------------------------------------------------------

    def _reply(
        self,
        request: Event,
        event_type: EventType,
        payload,
        session_id: str | None = None,
        turn_signature: str | None = None,
    ) -> None:
        """Emit one outbound event correlated to the originating request."""

        self._bus.emit(
            Event(
                type=event_type,
                source=Source.ORCHESTRATOR,
                payload=payload,
                request_id=request.request_id,
                session_id=session_id or request.session_id,
                turn_signature=turn_signature or request.turn_signature,
            )
        )

    def _accept(
        self,
        request: Event,
        summary: str,
        session_id: str | None = None,
        turn_signature: str | None = None,
    ) -> None:
        """Emit the acceptance handshake for a valid request."""

        self._reply(
            request,
            EventType.ACCEPTED,
            Accepted(request_type=request.type.value, summary=summary),
            session_id,
            turn_signature,
        )

    def _reject(self, request: Event, message: str, code: str = "INVALID_REQUEST") -> None:
        """Emit one recoverable error signal for a rejected request."""

        self._reply(
            request,
            EventType.ERROR,
            Error(request_type=request.type.value, code=code, message=message, recoverable=True),
        )

    # -- Workspace init ---------------------------------------------------------

    def _resolve_port_target(self, target_id: str) -> "RuntimeObject | None":
        """Resolve one port target. Only the Orchestrator may turn an ID into a runtime."""

        if self._runtime_registry is None or not target_id:
            return None
        return self._runtime_registry.get(target_id)

    def _find_runtime_by_kind(
        self,
        runtime_kind: str,
        source_runtime_id: str,
    ) -> "RuntimeObject | None":
        """Return a runtime serving one kind, creating it when that is what the kind means.

        The session is derived from the *asking* runtime's own record, never from an
        argument: a caller that could name the session could reach into another one.

        Cardinality decides what "any runtime of that kind" resolves to. A session host
        is shared, so the session's own is returned and created if absent. A per-request
        kind is *minted*: handing back a live job or subagent would deliver new work to
        a runtime already carrying someone else's. This is where "the Orchestrator
        creates a runtime because none can receive the request" becomes literal
        (refactor.md G6).
        """

        if self._runtime_registry is None or not source_runtime_id:
            return None
        source = self._runtime_registry.get(source_runtime_id)
        if source is None:
            return None
        session_id = source.record.session_id
        if not session_id:
            return None
        if runtime_kind in SESSION_HOST_RUNTIME_KINDS:
            try:
                return self._session_runtime(
                    session_id,
                    "agent" if runtime_kind == "agent" else "tool",
                )
            except Exception:  # noqa: BLE001
                return None
        if runtime_kind in PER_REQUEST_RUNTIME_KINDS:
            factory = self._runtime_factories.get(runtime_kind)
            if factory is None:
                return None
            try:
                return factory(session_id, source_runtime_id)
            except Exception:  # noqa: BLE001
                return None
        return None

    def register_runtime_factory(
        self,
        runtime_kind: str,
        factory: "Callable[[str, str], RuntimeObject | None]",
    ) -> None:
        """Register how one per-request runtime kind is minted.

        Called during workspace composition, once per per-request kind. The factory
        receives the session and the runtime that asked, and returns a fresh runtime
        ready to be sent its work as a package.
        """

        if runtime_kind not in PER_REQUEST_RUNTIME_KINDS:
            raise ValueError(
                f"Only per-request runtime kinds are minted on demand: {runtime_kind}"
            )
        self._runtime_factories[runtime_kind] = factory

    def _observe_port_send(self, target_id: str, package: dict) -> None:
        """Record one port send so developer mode sees runtime-to-runtime traffic.

        Ports are the reason the Orchestrator can watch everything: this traffic never
        touches the event bus, so without this tap it would be invisible.
        """

        recorder = self._activity_recorder
        if recorder is None:
            return
        name, _data = read_package(package)
        recorder.record(
            "port",
            Event(
                type=EventType.RUNTIME_INSTRUCTION,
                source=Source.ORCHESTRATOR,
                payload=RuntimeInstructionRequest(
                    runtime_id=target_id,
                    content=name,
                ),
            ),
        )

    def _start_activity_recorder(self, workspace: "Workspace") -> None:
        """Begin recording bus traffic when developer mode is on.

        `develop_mode` lives in the workspace `config.json` that the frontend already
        uses to turn on its protocol trace. Reading the same key here keeps one switch
        for one intent rather than two that can disagree.
        """

        try:
            raw = json.loads(
                (Path(workspace.root) / "config.json").read_text(encoding="utf-8")
            )
            cli_section = raw.get("cli") if isinstance(raw, dict) else None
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

    def _handle_workspace_init(self, request: Event) -> None:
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
        self._runtime_registry = context.runtime_registry
        self._runtime_router = RuntimeRouter(context.runtime_registry)
        context.subagent_service.set_result_sink(self._submit_background_result)
        context.shell_execution.set_result_sink(self._submit_background_result)
        self._confirmation_broker = ToolConfirmationBroker(context.session_service)
        self._runtime_subscription_remove = context.runtime_registry.subscribe(
            self._on_runtime_updated
        )
        try:
            self._rehydrate_session_hosts()
        except Exception as exc:  # noqa: BLE001
            context.stop()
            self._workspace = None
            self._ctx = None
            self._exec_tools = None
            self._runtime_registry = None
            self._runtime_router = None
            self._confirmation_broker = None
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
            EventType.WORKSPACE_STATUS,
            WorkspaceStatus(
                status="ready",
                root=str(workspace.root),
                paths=workspace.to_dict(),
            ),
        )

    # -- Fast, runtime-independent requests -------------------------------------

    def _handle_status_check(self, request: Event) -> None:
        """Confirm the orchestration layer is alive and ready."""

        own_status = self.check_status()
        units: dict[str, dict[str, str]] = {
            "communicate_io": self._bus.check_status().to_dict(),
            "orchestrator": own_status.to_dict(),
        }
        if self._ctx is None:
            absent = {"status": "None", "message": ""}
            units.update(
                {
                    name: dict(absent)
                    for name in (
                        "agent_runtime",
                        "storage_service",
                        "memory_system",
                        "model_gateway",
                        "tool_runtime",
                    )
                }
            )
            readiness = "uninitialized"
        else:
            units.update(self._ctx.unit_statuses())
            readiness = "ready"
        self._accept(request, "Request accepted.")
        self._reply(
            request,
            EventType.BACKEND_STATUS,
            BackendStatus(status=readiness, message=own_status.message, units=units),
        )

    # -- Frontend runtime controls ---------------------------------------------

    def _handle_runtime_list(self, request: Event) -> None:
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
            EventType.RUNTIME_CATALOG,
            RuntimeCatalog(runtimes=states),
            session_id=session_id,
        )

    def _handle_runtime_status(self, request: Event) -> None:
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
            EventType.RUNTIME_STATUS,
            RuntimeStatusPayload(runtime=_runtime_state(state)),
            session_id=session_id,
        )

    def _handle_runtime_cancel(self, request: Event) -> None:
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
            EventType.RUNTIME_CONTROL,
            RuntimeControl(
                action="cancel",
                runtime_id=payload.runtime_id,
                status=(snapshot.status if snapshot is not None else "unknown"),
                accepted=accepted,
                message=("Cancellation requested." if accepted else _runtime_route_message(reply)),
            ),
            session_id=session_id,
        )

    def _handle_runtime_instruction(self, request: Event) -> None:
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

        reply = self._route_frontend_runtime(
            request,
            session_id,
            payload.runtime_id,
            RuntimeMessageType.INSTRUCTION_SEND,
            RuntimeInstructionSend(
                build_package(
                    "session_input",
                    content=payload.content,
                    request=request,
                    runtime_control=True,
                    runtime_id=payload.runtime_id,
                )
            ),
            before_delivery=emit_accepted,
        )
        if reply is None or reply.message_type is not RuntimeMessageType.ACCEPTED:
            if not accepted:
                self._reject(
                    request,
                    _runtime_route_message(reply),
                    code="RUNTIME_UNAVAILABLE",
                )
            return
        self._reply(
            request,
            EventType.RUNTIME_CONTROL,
            RuntimeControl(
                action="instruction",
                runtime_id=payload.runtime_id,
                status="queued",
                message="Instruction queued.",
            ),
            session_id=session_id,
        )

    def _handle_runtime_subscribe(self, request: Event) -> None:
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
            EventType.RUNTIME_SUBSCRIPTION,
            RuntimeSubscription(runtime_id=runtime_id, enabled=payload.enabled),
            session_id=session_id,
        )

    def _runtime_request_session(self, request: Event) -> str | None:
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
        request: Event,
        session_id: str,
        runtime_id: str,
        message_type: RuntimeMessageType,
        payload=None,
        *,
        before_delivery: Callable[[], None] | None = None,
    ):
        """Adapt a frontend request to the existing internal runtime router."""

        if self._runtime_router is None:
            return None
        return self._runtime_router.route(
            RuntimeMessage(
                message_type=message_type,
                source_runtime_id=None,
                target_runtime_id=runtime_id,
                session_id=session_id,
                signature=request.request_id or new_message_id("runtime_control"),
                payload=payload if payload is not None else RuntimeEmpty(),
            ),
            before_delivery=before_delivery,
        )

    def _on_runtime_updated(self, snapshot: RuntimeSnapshot) -> None:
        """Project opt-in live lifecycle updates onto the frontend output plane."""

        with self._lock:
            watched = (
                snapshot.session_id in self._runtime_watch_all
                or snapshot.runtime_id
                in self._runtime_watches.get(snapshot.session_id, set())
            )
        if not watched:
            return
        self._bus.emit(
            Event(
                type=EventType.RUNTIME_UPDATED,
                source=Source.ORCHESTRATOR,
                payload=RuntimeUpdated(runtime=_runtime_state(snapshot)),
                session_id=snapshot.session_id,
            )
        )

    def _handle_session_create(self, request: Event) -> None:
        """Create one new session."""

        payload = request.payload
        session = self._ctx.session_service.create_session(
            title=str(getattr(payload, "title", None) or "New Session"),
            session_config=getattr(payload, "session_config", None),
            workspace=getattr(payload, "workspace", None),
        )
        session = self._ensure_session_runtimes(session.session_id)
        self._accept(request, "Session created.", session_id=session.session_id)
        self._reply(
            request,
            EventType.SESSION_STATUS,
            SessionStatus(status="created"),
            session_id=session.session_id,
        )

    def _handle_session_list(self, request: Event) -> None:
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
            EventType.SESSION_CATALOG,
            SessionCatalog(sessions=summaries),
        )

    def _handle_session_resume(self, request: Event) -> None:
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
                EventType.BUSY,
                Busy(request_type=request.type.value),
                session_id=session_id,
            )
            return
        try:
            session = self._ctx.session_service.touch_session(session_id, status="active")
            session = self._ensure_session_runtimes(session_id)
        except RuntimeError as exc:
            self._reject(request, str(exc), code="REQUEST_FAILED")
            return

        self._accept(request, "Session resumed.", session_id=session_id)
        main_agent = _main_agent(session)
        self._reply(
            request,
            EventType.SESSION_RESUMED,
            SessionResumed(
                title=session.title,
                status=session.status,
                updated_at=session.updated_at,
                main_runtime_id=session.main_runtime_id,
                agents={
                    runtime_id: agent.to_dict()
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
            ),
            session_id=session_id,
        )

    def _handle_session_config_update(self, request: Event) -> None:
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
                EventType.BUSY,
                Busy(
                    request_type=request.type.value,
                    active_signature=_active_signature(
                        self._session_runtime(session_id, "agent")
                    ),
                ),
                session_id=session_id,
            )
            return
        session = self._ctx.session_service.update_session_config(
            session_id,
            payload.session_config,
        )
        self._accept(request, "Session configuration updated.", session_id=session_id)
        self._reply(
            request,
            EventType.SESSION_UPDATED,
            _session_updated_payload(session, title_source="frontend"),
            session_id=session_id,
        )

    def _handle_session_stop(self, request: Event) -> None:
        """Stop a session, cancelling any run still active on it."""

        session_id = request.session_id
        if not session_id:
            self._reject(request, "A session_id is required to stop a session.")
            return

        if self._runtime_registry is not None:
            self._runtime_registry.stop_session(session_id, "session stopped")
        try:
            self._ctx.session_service.touch_session(session_id, status="stopped")
        except RuntimeError as exc:
            self._reject(request, str(exc), code="REQUEST_FAILED")
            return

        self._accept(request, "Session stopped.", session_id=session_id)
        self._reply(
            request, EventType.SESSION_STATUS, SessionStatus(status="stopped"), session_id=session_id
        )

    def _handle_secret_set(self, request: Event) -> None:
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

    def _handle_secret_status(self, request: Event) -> None:
        """Report whether a named secret is available, adopting one from the env."""

        secret_name = str(getattr(request.payload, "secret_name", None) or DEFAULT_SECRET_NAME)
        load_secret_from_environment(self._ctx.secret_store, secret_name)
        self._accept(request, "Secret status.")
        self._emit_secret_status(request, secret_name)

    def _emit_secret_status(self, request: Event, secret_name: str) -> None:
        """Emit the current status of one named secret (never the raw value)."""

        self._reply(
            request,
            EventType.SECRET_STATUS,
            SecretStatus(
                secret_name=secret_name,
                is_set=self._ctx.secret_store.has_secret(secret_name),
                masked=self._ctx.secret_store.get_masked_secret(secret_name),
            ),
        )

    def _handle_tool_confirm(self, request: Event) -> None:
        """Resume or reject one backend-owned paused tool call."""

        if not request.session_id or not isinstance(request.payload, ToolConfirm):
            self._reject(request, "A session_id and tool confirmation are required.")
            return
        if self._confirmation_broker is None:
            self._reject(request, "Tool confirmation service is unavailable.")
            return
        result = self._confirmation_broker.resolve(
            request.session_id,
            request.payload.signature,
            request.payload.decision,
            request.payload.message,
        )
        if result == "accepted":
            self._accept(request, "Tool confirmation accepted.")
            return
        messages = {
            "unknown": ("Unknown tool confirmation signature.", "UNKNOWN_TOOL_CONFIRMATION"),
            "stale": ("Tool confirmation was already resolved.", "STALE_TOOL_CONFIRMATION"),
            "invalid": ("Decision must be 'approve' or 'reject'.", "INVALID_DECISION"),
        }
        message, code = messages[result]
        self._reject(request, message, code=code)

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
        tool_runtime_id = session.tool_runtime_id

        if self._runtime_registry.get(main_runtime_id) is None:
            self._runtime_registry.create(
                runtime_kind="agent",
                session_id=session_id,
                runtime_id=main_runtime_id,
                module=AgentRuntimeModule(
                    self._ctx.main_agent_runtime_factory(),
                    self._execute_agent_turn,
                ),
                max_operations=1,
            )
            main_runtime = self._runtime_registry.get(main_runtime_id)
            if main_runtime is not None:
                main_runtime.set_inbox_pending_handler(self._wake_runtime)
        self._runtime_registry.create(
            runtime_kind="standby_tool",
            session_id=session_id,
            runtime_id=tool_runtime_id,
            module=StandbyToolModule(
                self._execute_standby_tool_operation,
                self._tool_operation_concurrency_class,
            ),
            # The wrapper permits nested coordination operations (delegation may
            # call back into shell/apply_patch). Tool policy remains exclusive by
            # default at the handler/resource layer when parallel dispatch lands.
            max_operations=8,
        )
        tool_runtime = self._runtime_registry.get(tool_runtime_id)
        if tool_runtime is not None:
            tool_runtime.set_inbox_pending_handler(self._drain_tool_inbox)
        return session

    def _drain_tool_inbox(self, runtime_id: str) -> None:
        """Start operations for tool packages queued on a standby tool runtime.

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
        for instruction in runtime.drain_instructions():
            name, data = read_package(instruction.payload)
            request = data.get("request")
            if name != "tool_exec" or not isinstance(request, Event):
                continue
            if not self._handle_tool_exec(request):
                try:
                    runtime.queue_instruction(instruction, notify=False)
                except Exception:  # noqa: BLE001
                    pass
                return

    def _tool_operation_concurrency_class(
        self,
        operation: StandbyToolPayload,
    ) -> str:
        """Return explicit opt-in concurrency metadata for one tool operation."""

        request = operation.request
        payload = request.payload if isinstance(request, Event) else None
        definition = (
            self._exec_tools.get_definition(payload.tool_name)
            if isinstance(payload, ToolExec) and self._exec_tools is not None
            else None
        )
        return definition.concurrency_class if definition is not None else "exclusive"

    def _session_runtime(self, session_id: str, kind: str) -> RuntimeObject:
        """Return one persistent session runtime, creating it when necessary."""

        session = self._ensure_session_runtimes(session_id)
        runtime_id = (
            session.main_runtime_id if kind == "agent" else session.tool_runtime_id
        )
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
        request = Event(
            type=EventType.RUN_MESSAGE,
            source=Source.ORCHESTRATOR,
            payload=RunMessage(content="", origin="runtime"),
            request_id=new_message_id("req_wake"),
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
        request: Event,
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
        request: Event,
        session_id: str,
        adapter_type: str,
    ) -> bool:
        """Attempt one admission for a drain-only turn."""

        return bool(
            runtime.start_operation(
                RuntimeOperationKey(
                    source_runtime_id="orchestrator",
                    signature=request.request_id or new_message_id("turn"),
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

    def _submit_background_result(self, result: BackgroundResult) -> None:
        """Send one background result to the session agent as an `update` package.

        Nothing in the transport promises a response to a request. This is simply an
        update naming the signature it concerns; the agent decides what an update about
        finished work means, and closes the request itself. Sending is also what wakes
        an idle agent: the runtime reports that it holds work with no worker to apply
        it, and starts a turn.
        """

        if self._runtime_registry is None or self._ctx is None:
            return
        try:
            runtime = self._session_runtime(result.session_id, "agent")
        except Exception:  # noqa: BLE001
            return

        response = RequestResponse(
            signature_id=result.signature,
            # This is the last report for that request: the work is over.
            stage=RequestStage.CLOSE,
            # The reporter's key for the work, so the requester can name this job
            # inside the reporting runtime.
            reporter_signature_id=result.runtime_id,
            content={"text": result.content, "success": result.success},
        )
        outcome = self.io.get_port(runtime.runtime_id).send(
            build_package(
                "update",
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
            return

    def has_active_run(self, session_id: str | None) -> bool:
        """Return whether the session-lifetime agent runtime has active work."""

        if not session_id:
            return False
        try:
            runtime = self._session_runtime(session_id, "agent")
        except RuntimeError:
            return False
        return runtime.check_status().active_operations > 0

    def _handle_run_stop(self, request: Event) -> None:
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
                    signature=request.request_id or new_message_id("runtime_control"),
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
                turn_signature=active_signature,
            )
            return

        self._reject(request, "No active run exists for the requested session.")

    def _handle_run_message(self, request: Event) -> None:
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
                EventType.BUSY,
                Busy(request_type=request.type.value),
                session_id=session_id,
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
                    EventType.AGENT_INSTRUCTION,
                    AgentInstruction(status="queued", runtime_id=runtime.runtime_id),
                    session_id=session_id,
                )

            signature = request.request_id or new_message_id("instruction")
            if self._runtime_router is None:
                self._reject(request, "Runtime router is unavailable.")
                return
            reply = self._runtime_router.route(
                RuntimeMessage(
                    message_type=RuntimeMessageType.INSTRUCTION_SEND,
                    source_runtime_id=None,
                    target_runtime_id=runtime.runtime_id,
                    session_id=session_id,
                    signature=signature,
                    payload=RuntimeInstructionSend(
                        build_package(
                            "session_input",
                            signature=signature,
                            content=content,
                            role=role,
                            origin=origin,
                            info_id=info_id,
                            request=request,
                        )
                    ),
                ),
                before_delivery=emit_queued,
            )
            if reply.message_type is RuntimeMessageType.ACCEPTED:
                return
            # The inbox accepts whether the runtime is idle or busy, so a rejection
            # here is a real refusal — a full mailbox or a closed runtime — not the
            # handoff race this branch used to work around. If the turn ends before
            # the instruction is applied, the runtime wakes itself (`_wake_runtime`).
            self._reject(
                request,
                getattr(reply.payload, "message", "Instruction was rejected."),
            )
            return

        key = RuntimeOperationKey(
            source_runtime_id="frontend",
            signature=request.request_id or new_message_id("turn"),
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

    def _execute_agent_turn(
        self,
        agent_engine: AgentRuntime,
        runtime_context: RuntimeOperationContext,
        payload: AgentTurnPayload,
    ) -> None:
        """Run one conversation turn to completion on a worker thread.

        The session config is whatever was stored at session creation; this path
        never overrides it, so the runtime just runs the message against it.
        """

        request = payload.request
        session_id = payload.session_id
        content = payload.content
        sink = GatewayEventSink(
            self._bus,
            request.request_id,
            confirmation_broker=self._confirmation_broker,
            cancellation=runtime_context.cancellation,
        )
        recovery_started = False
        recovery_status = "failed"
        result = None
        try:
            session = self._ctx.session_service.get_session(session_id)
            self._ctx.session_service.begin_turn_recovery(
                session_id,
                runtime_context.runtime_id,
                runtime_context.key.signature,
                request.request_id,
            )
            recovery_started = True
            if payload.origin == "user" and _should_run_initial_triage(session):
                self._run_initial_triage(session_id, content, sink)

            result = agent_engine.run_message(
                session_id=session_id,
                user_message=content,
                event_sink=sink,
                cancellation=runtime_context.cancellation,
                request_id=request.request_id,
                runtime_id=runtime_context.runtime_id,
                turn_signature=runtime_context.key.signature,
                instruction_source=runtime_context.drain_instructions,
                instruction_applied=self._emit_instruction_applied,
                instruction_rejected=self._emit_instruction_rejected,
                request_controller=runtime_context.requests,
                conduit=runtime_context.conduit,
                input_role=payload.role,
                input_origin=payload.origin,
                input_info_id=payload.info_id,
            )

            updated_session = self._ctx.session_service.get_session(result.session_id)
            if result.status == "interrupted":
                recovery_status = "interrupted"
                # The runtime already emitted the interrupted run status while
                # unwinding; close out the request so a client waiting on this turn
                # does not hang.
                sink.emit(
                    EventType.SESSION_UPDATED,
                    _session_updated_payload(updated_session, result.session_metadata),
                    result.session_id,
                )
                sink.emit(
                    EventType.RUN_RESPONSE,
                    RunResponse(content=result.response_text, mode="interrupted"),
                    result.session_id,
                    result.turn_signature,
                )
                return

            if result.status == "yielded":
                recovery_status = "completed"
                sink.emit(
                    EventType.SESSION_UPDATED,
                    _session_updated_payload(updated_session, result.session_metadata),
                    result.session_id,
                )
                sink.emit(
                    EventType.RUN_RESPONSE,
                    RunResponse(content="", mode="yielded"),
                    result.session_id,
                    result.turn_signature,
                )
                return

            recovery_status = "completed"
            sink.emit(
                EventType.SESSION_UPDATED,
                _session_updated_payload(updated_session, result.session_metadata),
                result.session_id,
            )
            sink.emit(
                EventType.RUN_RESPONSE,
                RunResponse(content=result.response_text),
                result.session_id,
                result.turn_signature,
            )
        except (SessionConfigurationError, RuntimeError) as exc:
            self._reject(request, str(exc), code="REQUEST_FAILED")
        except Exception as exc:  # noqa: BLE001
            self._reject(request, str(exc), code="REQUEST_FAILED")
        finally:
            if recovery_started:
                try:
                    self._ctx.session_service.finish_turn_recovery(
                        session_id,
                        runtime_context.key.signature,
                        recovery_status,
                    )
                except Exception:  # noqa: BLE001
                    pass
            # An instruction accepted after the agent's last safe checkpoint cannot
            # silently remain in the frontend's in-flight set once this turn is
            # terminal — but only a frontend-originated one has a caller waiting.
            # Anything else (a runtime reporting through a port) belongs to the inbox:
            # re-queuing it wakes a fresh turn instead of discarding the report.
            requeue: list[RuntimeInstruction] = []
            for instruction in runtime_context.drain_instructions():
                _name, data = read_package(instruction.payload)
                if isinstance(data.get("request"), Event):
                    self._emit_instruction_rejected(instruction)
                else:
                    requeue.append(instruction)
            owner = (
                self._runtime_registry.get(runtime_context.runtime_id)
                if self._runtime_registry is not None
                else None
            )
            for instruction in requeue:
                if owner is None:
                    break
                try:
                    owner.queue_instruction(instruction)
                except Exception:  # noqa: BLE001
                    pass
            if result is not None:
                for callback in result.after_yield:
                    callback()

    # -- Tool execution (inversion) ---------------------------------------------

    def _handle_tool_exec(self, request: Event) -> bool:
        """Start one signed tool request on the session's Standby Tool Runtime.

        Returns whether the operation started. A refusal here is capacity, not
        failure — the caller puts the package back so it starts when room frees.
        """

        payload = request.payload
        if not isinstance(payload, ToolExec) or not request.session_id:
            return True
        if not payload.source_runtime_id or not payload.signature:
            return True
        self._ensure_session_runtimes(request.session_id)
        tool_runtime = self._session_runtime(request.session_id, "tool")
        source_runtime_id = payload.source_runtime_id
        key = RuntimeOperationKey(
            source_runtime_id=source_runtime_id,
            signature=payload.signature,
        )
        started = tool_runtime.start_operation(
            key,
            StandbyToolPayload(request=request),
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
                RuntimeResourceClaim("standby_tool", request.session_id),
                RuntimeResourceClaim("tool", payload.tool_name or "unknown"),
            ),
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

    def _deliver_runtime_response(
        self,
        delivering_runtime_id: str,
        source_runtime_id: str,
        session_id: str,
        signature: str,
        result: ToolResult,
    ) -> bool:
        """Route a transient signed response through the runtime control plane."""

        if self._runtime_router is None:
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
        return reply.message_type is RuntimeMessageType.ACCEPTED

    def _execute_standby_tool_operation(
        self,
        runtime_context: RuntimeOperationContext,
        operation: StandbyToolPayload,
    ) -> ToolResult:
        """Execute one operation inside the persistent Standby Tool Runtime."""

        request = operation.request
        payload = request.payload
        if not isinstance(payload, ToolExec):
            return ToolResult(tool_name="tool", success=False, error="Invalid tool request.")

        session_id = request.session_id or ""
        turn_signature = request.turn_signature or ""

        # A fresh sink bound to the parent request correlates stream chunks (and any
        # nested subagent events) back to the originating run.
        sink = GatewayEventSink(self._bus, request.request_id)
        session_config: dict[str, object] | None = None
        try:
            session_config = self._ctx.session_service.get_agent_config(
                session_id,
                payload.source_runtime_id,
            )
        except Exception:  # noqa: BLE001
            session_config = None

        exec_ref = ToolExecRequest(
            tool_name=payload.tool_name,
            source_runtime_id=payload.source_runtime_id,
            signature=payload.signature,
            arguments=payload.arguments,
            session_id=session_id,
            turn_signature=turn_signature,
            workspace=payload.workspace,
            stream_id=payload.stream_id,
            request_id=request.request_id,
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
            request_id=request.request_id,
            runtime_id=runtime_context.runtime_id,
            source_runtime_id=runtime_context.key.source_runtime_id,
        )
        try:
            return self._exec_tools.call(payload.tool_name, payload.arguments, context)
        except Exception as exc:  # noqa: BLE001
            return ToolResult(
                tool_name=payload.tool_name or "tool",
                success=False,
                error=str(exc),
            )

    def _emit_instruction_applied(self, instruction: RuntimeInstruction) -> None:
        """Complete the frontend lifecycle for one applied agent instruction."""

        self._emit_instruction_status(instruction, "applied")

    def _emit_instruction_rejected(self, instruction: RuntimeInstruction) -> None:
        """Close one instruction lifecycle when its active turn is interrupted."""

        self._emit_instruction_status(instruction, "rejected")

    def _emit_instruction_status(
        self,
        instruction: RuntimeInstruction,
        status: str,
    ) -> None:
        """Emit one terminal frontend instruction lifecycle state."""

        _name, payload = read_package(instruction.payload)
        request = payload.get("request")
        if not isinstance(request, Event) or not request.session_id:
            return
        if bool(payload.get("runtime_control")):
            runtime_id = str(payload.get("runtime_id") or "")
            self._reply(
                request,
                EventType.RUNTIME_CONTROL,
                RuntimeControl(
                    action="instruction",
                    runtime_id=runtime_id,
                    status=status,
                    message=f"Instruction {status}.",
                ),
                session_id=request.session_id,
            )
            return
        runtime = self._session_runtime(request.session_id, "agent")
        self._reply(
            request,
            EventType.AGENT_INSTRUCTION,
            AgentInstruction(status=status, runtime_id=runtime.runtime_id),
            session_id=request.session_id,
        )

    def _run_initial_triage(self, session_id: str, content: str, sink: GatewayEventSink) -> None:
        """Classify a new session and emit the resulting metadata update."""

        session = self._ctx.session_service.get_session(session_id)
        main_agent = _main_agent(session)
        triage_decision = self._ctx.triage_service.triage_first_message(
            user_message=content,
            session_config=self._ctx.session_service.get_agent_config(
                session_id,
                main_agent.runtime_id,
            ),
        )
        session = self._ctx.session_service.apply_triage_result(
            session_id=session_id,
            title=triage_decision.session_title,
            triage_config={
                "agent_category": triage_decision.category,
                "instruction_names": triage_decision.instruction_names,
            },
        )
        sink.emit(
            EventType.SESSION_UPDATED,
            _session_updated_payload(session, session.session_metadata, title_source="triage"),
            session_id,
        )

    # -- Helpers ----------------------------------------------------------------

def _session_updated_payload(
    session,
    session_metadata: dict | None = None,
    title_source: str = "backend",
) -> SessionUpdated:
    """Build the session-updated indicator from a session record."""

    main_agent = _main_agent(session)
    config = main_agent.config if isinstance(main_agent.config, dict) else {}
    category = config.get("agent_category")
    names = config.get("instruction_names")
    return SessionUpdated(
        title=session.title,
        title_source=title_source,
        agent_category=category if isinstance(category, str) and category else None,
        instruction_names=(
            tuple(item for item in names if isinstance(item, str))
            if isinstance(names, list)
            else ()
        ),
        session_metadata=dict(session_metadata) if session_metadata else None,
        model=main_agent.model or None,
    )


def _runtime_state(state: RuntimeSnapshot | RuntimeRecord) -> RuntimeState:
    """Translate internal lifecycle state into the typed frontend projection."""

    return RuntimeState(
        runtime_id=state.runtime_id,
        runtime_kind=state.runtime_kind,
        session_id=state.session_id,
        parent_runtime_id=state.parent_runtime_id,
        signature=state.signature,
        status=state.status,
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


def _runtime_route_message(reply) -> str:
    """Extract a stable frontend error from one internal routing reply."""

    if reply is None:
        return "Runtime router is unavailable."
    message = getattr(reply.payload, "message", None)
    return str(message or "Runtime request was rejected.")

def _should_run_initial_triage(session) -> bool:
    """Return whether the orchestrator should classify the session before first run.

    Triage runs only once per session. The decision is made purely from the session's
    stored config: if it already carries an agent category — set explicitly at
    `SESSION_CREATE` or written by a prior triage — the session is already classified
    and triage is skipped. (There is no per-message config to consult, since
    `RUN_MESSAGE` carries only content.)
    """

    session_config = _main_agent(session).config
    if isinstance(session_config, dict):
        existing_category = session_config.get("agent_category")
        if isinstance(existing_category, str) and existing_category.strip():
            return False

    return True


def _main_agent(session):
    """Return the session's designated user-facing agent."""

    return session.agents[session.main_runtime_id]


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

    return (message.role == "user" and message.origin == "user") or (
        message.role == "agent"
        and message.origin == "agent"
        and not message.tool_calls
    )
