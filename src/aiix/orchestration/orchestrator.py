"""The always-on orchestration layer for aiix.

The orchestrator is the communication center between a frontend and the agent
runtime. It reads every inbound `Event` from one `EventBus` (emergency plane first,
then input) and pushes every reply back onto the same bus's output plane. It hosts
the session, run, memory, and secret services and owns run concurrency,
interruption, and tool execution.

Concurrency model
-----------------
- **One dispatch loop.** `run_forever` reads events sequentially and returns each to
  a handler quickly. Fast requests (status, secrets, session create/stop, interrupt)
  are serviced inline; a `RUN_MESSAGE` is validated, accepted, and handed to a
  run-worker thread.
- **One active run per session.** A second `RUN_MESSAGE` for a busy session gets a
  `BUSY` signal.
- **Full tool inversion.** A run worker does not execute tools; it emits a
  `TOOL_EXEC` event back onto the input plane and blocks for the result. The dispatch
  loop hands each `TOOL_EXEC` to a tool-executor thread, so the loop is never blocked
  by tool work and can still service an emergency stop.
- **Emergency stop.** `RUN_STOP` arrives on the emergency plane and is serviced ahead
  of queued input. It cancels the run's `CancellationToken`, which both unwinds the
  run loop at its next checkpoint and lets a live shell subprocess's watchdog kill it.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Callable

from aiix.config.session_config import SessionConfigurationError
from aiix.domain.protocol import new_message_id
from aiix.orchestration.event_bus import EventBus
from aiix.orchestration.event_contract import (
    Accepted,
    BackendStatus,
    Busy,
    Error,
    Event,
    EventType,
    RunResponse,
    SecretStatus,
    SessionCatalog,
    SessionConfigUpdate,
    SessionResume,
    SessionResumed,
    SessionStatus,
    SessionUpdated,
    Source,
    ToolExec,
    WorkspaceStatus,
)
from aiix.orchestration.event_sink import GatewayEventSink
from aiix.orchestration.workspace import (
    Workspace,
    WorkspaceError,
    initialize_workspace,
    load_core_config,
)
from aiix.runtime.cancellation import CancellationToken
from aiix.runtime.tool_gateway import ToolExecRequest
from aiix.runtime.tool_registry import ToolExecutionContext, ToolRegistry, ToolResult
from aiix.security.secret_store import DEFAULT_SECRET_NAME, load_secret_from_environment
from aiix.unit import AiixUnit

if TYPE_CHECKING:
    from aiix.bootstrap import ApplicationContext


@dataclass(slots=True)
class _ActiveRun:
    """Track one in-flight run so it can be interrupted or awaited on shutdown."""

    thread: threading.Thread
    cancellation: CancellationToken
    request_id: str | None


@dataclass
class _ToolExecWaiter:
    """Correlate one `TOOL_EXEC` event with the executor thread's result."""

    done: threading.Event = field(default_factory=threading.Event)
    result: ToolResult | None = None


class PendingToolExecs:
    """Thread-safe registry pairing an `exec_id` with its result waiter."""

    def __init__(self) -> None:
        """Create an empty pending-exec registry."""

        self._lock = threading.Lock()
        self._waiters: dict[str, _ToolExecWaiter] = {}

    def register(self, exec_id: str) -> _ToolExecWaiter:
        """Register and return a fresh waiter for one tool exec."""

        waiter = _ToolExecWaiter()
        with self._lock:
            self._waiters[exec_id] = waiter
        return waiter

    def resolve(self, exec_id: str, result: ToolResult) -> None:
        """Deliver the executed tool's result and wake the waiting run worker."""

        with self._lock:
            waiter = self._waiters.pop(exec_id, None)
        if waiter is not None:
            waiter.result = result
            waiter.done.set()

    def fail_all(self, error: str) -> None:
        """Resolve every outstanding waiter with a failure (used on shutdown)."""

        with self._lock:
            waiters = list(self._waiters.values())
            self._waiters.clear()
        for waiter in waiters:
            if not waiter.done.is_set():
                waiter.result = ToolResult(tool_name="tool", success=False, error=error)
                waiter.done.set()


class BusToolGateway:
    """Runtime-facing tool gateway that round-trips through the `EventBus`.

    The runtime calls `execute`; this gateway emits a `TOOL_EXEC` event onto the
    input plane (`source: agent_runtime`) and blocks on a pending waiter that the
    orchestrator's executor fills. The `event_sink`/`session_config`/`cancellation`
    arguments are accepted for interface parity with `LocalToolGateway` but are
    reconstructed orchestrator-side from the event, so they are not sent.
    """

    def __init__(self, bus: EventBus, pending: PendingToolExecs) -> None:
        """Store the bus and the pending-exec registry."""

        self._bus = bus
        self._pending = pending

    def execute(
        self,
        exec_request: ToolExecRequest,
        *,
        event_sink: object,
        session_config: dict[str, object] | None,
        cancellation: object,
    ) -> ToolResult:
        """Ask the orchestrator to run one tool and block for its result."""

        exec_id = new_message_id("exec")
        waiter = self._pending.register(exec_id)
        self._bus.put_input(
            Event(
                type=EventType.TOOL_EXEC,
                source=Source.AGENT_RUNTIME,
                payload=ToolExec(
                    exec_id=exec_id,
                    tool_call_id=exec_request.tool_call_id,
                    tool_name=exec_request.tool_name,
                    arguments=exec_request.arguments,
                    agent_id=exec_request.agent_id,
                    workspace=exec_request.workspace,
                    stream_id=exec_request.stream_id,
                ),
                request_id=exec_request.request_id,
                session_id=exec_request.session_id,
                run_id=exec_request.run_id,
            )
        )
        waiter.done.wait()
        if waiter.result is not None:
            return waiter.result
        return ToolResult(
            tool_name=exec_request.tool_name,
            success=False,
            error="Tool execution returned no result.",
        )


class Orchestrator(AiixUnit):
    """Route contract events to services and the runtime through one `EventBus`."""

    def __init__(
        self,
        context_factory: Callable[[Workspace, dict], ApplicationContext],
        bus: EventBus,
        pending: PendingToolExecs,
    ) -> None:
        """Store the event bus and the factory that binds services to a workspace.

        The orchestrator starts **uninitialized**: its services do not exist until a
        `request.workspace.init` establishes the workspace (see §Workspace init).
        Every other request is rejected until then.
        """

        super().__init__()
        self._context_factory = context_factory
        self._bus = bus
        self._pending = pending
        self._ctx: ApplicationContext | None = None
        self._exec_tools: ToolRegistry | None = None
        self._workspace: Workspace | None = None
        self._stop_requested = False
        self._active_runs: dict[str, _ActiveRun] = {}
        self._active_command_tool_calls: set[str] = set()
        self._run_tokens: dict[str, CancellationToken] = {}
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
        self._ctx.session_service.get_agent(session_id, session.main_agent_id)
        return {
            "agent_id": session.main_agent_id,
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
        bypasses AgentRuntime, so the invoking agent gains no messages or runs.
        Tools remain free to perform their own documented side effects, including
        creating a nested agent through ``call_subagent``.
        """

        if self._ctx is None or self._exec_tools is None:
            raise RuntimeError("The workspace is not initialized.")
        session = self._ctx.session_service.get_session(session_id)
        agent = self._ctx.session_service.get_agent(
            session_id,
            session.main_agent_id,
        )
        definitions = {
            definition.name: definition
            for definition in self._exec_tools.list_definitions()
        }
        if tool_name not in definitions:
            raise KeyError(tool_name)

        with self._lock:
            if session_id in self._active_runs:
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
                agent_id=agent.agent_id,
                tool_name=tool_name,
                arguments=arguments,
            )
            try:
                event_sink = GatewayEventSink(self._bus, record.command_call_id)
                execution_context = ToolExecutionContext(
                    tool_call_id=record.command_call_id,
                    event_sink=event_sink,
                    session_id=session_id,
                    agent_id=agent.agent_id,
                    workspace=agent.workspace,
                    session_config=self._ctx.session_service.get_agent_config(
                        session_id,
                        agent.agent_id,
                    ),
                    command_call_id=record.command_call_id,
                    request_id=record.command_call_id,
                )
                result = self._exec_tools.call(
                    tool_name,
                    dict(arguments),
                    execution_context,
                )
            except Exception as exc:  # noqa: BLE001
                result = ToolResult(
                    tool_name=tool_name,
                    success=False,
                    error=str(exc),
                )
            spawned_agent_ids: list[str] = []
            spawned_agent_id = result.output.get("agent_id")
            if isinstance(spawned_agent_id, str) and spawned_agent_id:
                spawned_agent_ids.append(spawned_agent_id)
            completed = self._ctx.session_service.finish_command_tool_call(
                session_id,
                record.command_call_id,
                result=result.to_dict(),
                spawned_agent_ids=spawned_agent_ids,
            )
            return {
                "command_call_id": completed.command_call_id,
                "tool_name": completed.tool_name,
                "arguments": dict(completed.arguments),
                "result": dict(completed.result or {}),
                "session_recorded": True,
                "agent_transcript_recorded": False,
                "spawned_agent_ids": list(completed.spawned_agent_ids),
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
        """Cancel in-flight runs, fail pending tool execs, and join run workers."""

        with self._lock:
            active_runs = list(self._active_runs.values())
        for active_run in active_runs:
            active_run.cancellation.cancel()
        self._pending.fail_all("Orchestrator is shutting down.")
        for active_run in active_runs:
            active_run.thread.join(timeout=5.0)
        if self._ctx is not None:
            self._ctx.stop()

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
            EventType.TOOL_EXEC: self._handle_tool_exec,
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
        run_id: str | None = None,
    ) -> None:
        """Emit one outbound event correlated to the originating request."""

        self._bus.emit(
            Event(
                type=event_type,
                source=Source.ORCHESTRATOR,
                payload=payload,
                request_id=request.request_id,
                session_id=session_id or request.session_id,
                run_id=run_id or request.run_id,
            )
        )

    def _accept(self, request: Event, summary: str, session_id: str | None = None, run_id: str | None = None) -> None:
        """Emit the acceptance handshake for a valid request."""

        self._reply(
            request,
            EventType.ACCEPTED,
            Accepted(request_type=request.type.value, summary=summary),
            session_id,
            run_id,
        )

    def _reject(self, request: Event, message: str, code: str = "INVALID_REQUEST") -> None:
        """Emit one recoverable error signal for a rejected request."""

        self._reply(
            request,
            EventType.ERROR,
            Error(request_type=request.type.value, code=code, message=message, recoverable=True),
        )

    # -- Workspace init ---------------------------------------------------------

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
        self._exec_tools = context.exec_tool_registry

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

    def _handle_session_create(self, request: Event) -> None:
        """Create one new session."""

        payload = request.payload
        session = self._ctx.session_service.create_session(
            title=str(getattr(payload, "title", None) or "New Session"),
            session_config=getattr(payload, "session_config", None),
            workspace=getattr(payload, "workspace", None),
        )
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
                    message.role == "assistant" and not message.tool_calls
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
                "last_run_status": (
                    _main_agent(session).runs[-1].status
                    if _main_agent(session).runs
                    else None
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
            stale_run = self._ctx.run_service.get_active_run(session_id)
            if stale_run is not None:
                self._ctx.run_service.interrupt_run(stale_run.run_id)
            session = self._ctx.session_service.touch_session(session_id, status="active")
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
                main_agent_id=session.main_agent_id,
                agents={
                    agent_id: agent.to_dict()
                    for agent_id, agent in session.agents.items()
                },
                session_config=self._ctx.session_service.get_agent_config(
                    session_id,
                    main_agent.agent_id,
                ),
                session_metadata=dict(session.session_metadata),
                command_tool_calls=tuple(
                    record.to_dict() for record in session.command_tool_calls
                ),
                messages=tuple(
                    {
                        "role": message.role,
                        "content": message.content,
                        "created_at": message.created_at,
                    }
                    for message in main_agent.messages
                    if _is_visible_chat_message(message)
                ),
                runs=tuple(run.to_dict() for run in main_agent.runs),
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
                    active_run_id=(
                        active.run_id
                        if (active := self._ctx.run_service.get_active_run(session_id))
                        else None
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

        self._cancel_active_run(session_id)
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
        """Reject tool confirmation until interactive approval is implemented."""

        self._reject(
            request,
            "Interactive tool confirmation is not implemented yet.",
            code="NOT_IMPLEMENTED",
        )

    # -- Run control ------------------------------------------------------------

    def has_active_run(self, session_id: str | None) -> bool:
        """Return whether a live run worker is active for the given session."""

        if not session_id:
            return False
        with self._lock:
            active_run = self._active_runs.get(session_id)
        return active_run is not None and active_run.thread.is_alive()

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

        with self._lock:
            active_run = self._active_runs.get(session_id)

        stored_run = self._ctx.run_service.get_active_run(session_id)
        if active_run is not None and active_run.thread.is_alive():
            active_run.cancellation.cancel()
            self._accept(
                request,
                "Run interrupt requested.",
                session_id=session_id,
                run_id=stored_run.run_id if stored_run else None,
            )
            return

        if stored_run is not None:
            self._ctx.run_service.interrupt_run(stored_run.run_id)
            self._accept(
                request, "Run interrupted.", session_id=session_id, run_id=stored_run.run_id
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
            active_run = self._active_runs.get(session_id)
            direct_tool_call_active = session_id in self._active_command_tool_calls
        if direct_tool_call_active or (
            active_run is not None and active_run.thread.is_alive()
        ):
            stored_run = self._ctx.run_service.get_active_run(session_id)
            self._reply(
                request,
                EventType.BUSY,
                Busy(
                    request_type=request.type.value,
                    active_run_id=stored_run.run_id if stored_run else None,
                ),
                session_id=session_id,
            )
            return

        # Resolve the pre-created session; an unknown one is a client error.
        try:
            self._ctx.session_service.get_session(session_id)
        except (SessionConfigurationError, RuntimeError) as exc:
            self._reject(request, str(exc), code="REQUEST_FAILED")
            return

        self._accept(request, "Run accepted.", session_id=session_id)

        cancellation = CancellationToken()
        worker = threading.Thread(
            target=self._execute_run,
            args=(request, session_id, content, cancellation),
            name=f"aiix-run-{session_id}",
            daemon=True,
        )
        with self._lock:
            self._active_runs[session_id] = _ActiveRun(
                thread=worker,
                cancellation=cancellation,
                request_id=request.request_id,
            )
            if request.request_id:
                self._run_tokens[request.request_id] = cancellation
        worker.start()

    def _execute_run(
        self,
        request: Event,
        session_id: str,
        content: str,
        cancellation: CancellationToken,
    ) -> None:
        """Run one conversation turn to completion on a worker thread.

        The session config is whatever was stored at session creation; this path
        never overrides it, so the runtime just runs the message against it.
        """

        sink = GatewayEventSink(self._bus, request.request_id)
        try:
            session = self._ctx.session_service.get_session(session_id)
            if _should_run_initial_triage(session):
                self._run_initial_triage(session_id, content, sink)

            result = self._ctx.runtime.run_message(
                session_id=session_id,
                user_message=content,
                event_sink=sink,
                cancellation=cancellation,
                request_id=request.request_id,
            )

            updated_session = self._ctx.session_service.get_session(result.session_id)
            if result.status == "interrupted":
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
                    result.run_id,
                )
                return

            sink.emit(
                EventType.SESSION_UPDATED,
                _session_updated_payload(updated_session, result.session_metadata),
                result.session_id,
            )
            sink.emit(
                EventType.RUN_RESPONSE,
                RunResponse(content=result.response_text),
                result.session_id,
                result.run_id,
            )
        except (SessionConfigurationError, RuntimeError) as exc:
            self._reject(request, str(exc), code="REQUEST_FAILED")
        except Exception as exc:  # noqa: BLE001
            self._reject(request, str(exc), code="REQUEST_FAILED")
        finally:
            with self._lock:
                self._active_runs.pop(session_id, None)
                if request.request_id:
                    self._run_tokens.pop(request.request_id, None)

    # -- Tool execution (inversion) ---------------------------------------------

    def _handle_tool_exec(self, request: Event) -> None:
        """Run one runtime-requested tool on a dedicated executor thread.

        The executor is its own thread so the dispatch loop is never blocked by tool
        work — an emergency stop can still land while a shell command runs.
        """

        worker = threading.Thread(
            target=self._execute_tool,
            args=(request,),
            name="aiix-tool-exec",
            daemon=True,
        )
        worker.start()

    def _execute_tool(self, request: Event) -> None:
        """Execute one tool for a `TOOL_EXEC` event and resolve its waiter."""

        payload = request.payload
        if not isinstance(payload, ToolExec):
            return

        session_id = request.session_id or ""
        run_id = request.run_id or ""

        # A fresh sink bound to the parent request correlates stream chunks (and any
        # nested subagent events) back to the originating run.
        sink = GatewayEventSink(self._bus, request.request_id)
        token = self._run_tokens.get(request.request_id) if request.request_id else None

        session_config: dict[str, object] | None = None
        try:
            session_config = self._ctx.session_service.get_agent_config(
                session_id,
                payload.agent_id or None,
            )
        except Exception:  # noqa: BLE001
            session_config = None

        exec_ref = ToolExecRequest(
            tool_call_id=payload.tool_call_id,
            tool_name=payload.tool_name,
            arguments=payload.arguments,
            session_id=session_id,
            agent_id=payload.agent_id,
            run_id=run_id,
            workspace=payload.workspace,
            stream_id=payload.stream_id,
            request_id=request.request_id,
        )
        context = ToolExecutionContext(
            tool_call_id=payload.tool_call_id,
            stream_id=payload.stream_id,
            emit_stream=lambda channel, content: sink.on_tool_stream(exec_ref, channel, content),
            event_sink=sink,
            session_id=session_id,
            agent_id=payload.agent_id or None,
            run_id=run_id,
            workspace=payload.workspace or None,
            session_config=session_config,
            cancellation=token,
            request_id=request.request_id,
        )
        try:
            result = self._exec_tools.call(payload.tool_name, payload.arguments, context)
        except Exception as exc:  # noqa: BLE001
            result = ToolResult(tool_name=payload.tool_name or "tool", success=False, error=str(exc))
        self._pending.resolve(payload.exec_id, result)

    def _run_initial_triage(self, session_id: str, content: str, sink: GatewayEventSink) -> None:
        """Classify a new session and emit the resulting metadata update."""

        session = self._ctx.session_service.get_session(session_id)
        main_agent = _main_agent(session)
        triage_decision = self._ctx.triage_service.triage_first_message(
            user_message=content,
            session_config=self._ctx.session_service.get_agent_config(
                session_id,
                main_agent.agent_id,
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

    def _cancel_active_run(self, session_id: str) -> None:
        """Signal cancellation for a session's live run worker if one exists."""

        with self._lock:
            active_run = self._active_runs.get(session_id)
        if active_run is not None and active_run.thread.is_alive():
            active_run.cancellation.cancel()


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

    return session.agents[session.main_agent_id]


def _is_visible_chat_message(message) -> bool:
    """Return whether a persisted model message belongs in frontend chat history."""

    return message.role == "user" or (
        message.role == "assistant" and not message.tool_calls
    )
