"""The always-on orchestration layer for aiix.

The orchestrator is the communication center between a frontend and the agent
runtime. It reads every inbound gateway request from one `InterfaceIO` (emergency
plane first, then input) and pushes every reply back onto the same conduit's output
plane. It hosts the session, run, memory, and secret services and owns run
concurrency, interruption, and tool execution.

This replaces the old `ApplicationCore` + `OutputChannel` + stdio boundary. There
is no transport: the frontend and the orchestrator share the in-memory
`InterfaceIO` in one process.

Concurrency model
-----------------
- **One dispatch loop.** `run_forever` reads requests sequentially and returns each
  to a handler quickly. Fast requests (status, secrets, session create/stop,
  interrupt) are serviced inline; a `request.run.message` is validated, accepted,
  and handed to a run-worker thread.
- **One active run per session.** A second `request.run.message` for a busy session
  gets `signal.busy`.
- **Full tool inversion.** A run worker does not execute tools; it emits
  `request.tool.exec` back onto the input plane and blocks for the result. The
  dispatch loop hands each `request.tool.exec` to a tool-executor thread, so the
  loop is never blocked by tool work and can still service an emergency stop.
- **Emergency stop.** `request.run.stop` arrives on the emergency plane and is
  serviced ahead of queued input. It cancels the run's `CancellationToken`, which
  both unwinds the run loop at its next checkpoint and lets a live shell
  subprocess's watchdog kill it mid-flight.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from aiix.config.session_config import SessionConfigurationError
from aiix.domain.protocol import (
    ProtocolMessage,
    build_backend_status_event,
    build_busy_signal,
    build_error_signal,
    build_run_response_event,
    build_run_status_event,
    build_secret_status_event,
    build_session_status_event,
    build_session_updated_event,
    build_signal_accepted,
    build_tool_exec_request,
)
from aiix.orchestration.event_sink import GatewayEventSink
from aiix.orchestration.io import InterfaceIO
from aiix.runtime.cancellation import CancellationToken
from aiix.runtime.tool_gateway import ToolExecRequest
from aiix.runtime.tool_registry import ToolExecutionContext, ToolRegistry, ToolResult
from aiix.security.secret_store import DEFAULT_SECRET_NAME, load_secret_from_environment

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
    """Correlate one `request.tool.exec` with the executor thread's result."""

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
            waiters = list(self._waiters.items())
            self._waiters.clear()
        for _, waiter in waiters:
            if not waiter.done.is_set():
                waiter.result = ToolResult(tool_name="tool", success=False, error=error)
                waiter.done.set()


class IOToolGateway:
    """Runtime-facing tool gateway that round-trips through the `InterfaceIO`.

    The runtime calls `execute`; this gateway emits a `request.tool.exec` onto the
    input plane (`source: agent_runtime`) and blocks on a pending waiter that the
    orchestrator's executor fills. The `event_sink`/`session_config`/`cancellation`
    arguments are accepted for interface parity with `LocalToolGateway` but are
    reconstructed orchestrator-side from the exec envelope, so they are not sent.
    """

    def __init__(self, io: InterfaceIO, pending: PendingToolExecs) -> None:
        """Store the conduit and the pending-exec registry."""

        self._io = io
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

        from aiix.domain.protocol import new_message_id

        exec_id = new_message_id("exec")
        waiter = self._pending.register(exec_id)
        envelope = build_tool_exec_request(
            exec_id=exec_id,
            tool_call_id=exec_request.tool_call_id,
            tool_name=exec_request.tool_name,
            arguments=exec_request.arguments,
            session_id=exec_request.session_id,
            run_id=exec_request.run_id,
            stream_id=exec_request.stream_id,
            request_id=exec_request.request_id,
        )
        self._io.put_input(envelope.to_dict())
        waiter.done.wait()
        if waiter.result is not None:
            return waiter.result
        return ToolResult(
            tool_name=exec_request.tool_name,
            success=False,
            error="Tool execution returned no result.",
        )


class Orchestrator:
    """Route gateway requests to services and the runtime through one `InterfaceIO`."""

    def __init__(
        self,
        context: ApplicationContext,
        io: InterfaceIO,
        pending: PendingToolExecs,
        exec_tool_registry: ToolRegistry,
    ) -> None:
        """Store the shared services, the conduit, and the execution tool registry."""

        self._ctx = context
        self._io = io
        self._pending = pending
        self._exec_tools = exec_tool_registry
        self._active_runs: dict[str, _ActiveRun] = {}
        self._run_tokens: dict[str, CancellationToken] = {}
        self._lock = threading.Lock()

    # -- Dispatch loop ----------------------------------------------------------

    def run_forever(self) -> None:
        """Read inbound requests (emergency first) and dispatch until end-of-input."""

        try:
            while True:
                message = self._io.read_next(timeout=None)
                if message is None:
                    break
                self._handle_message(message)
        finally:
            self.shutdown()

    def _handle_message(self, message: dict) -> None:
        """Parse one inbound envelope and dispatch it, guarding against failures."""

        try:
            request = ProtocolMessage.from_dict(message)
        except Exception as exc:  # noqa: BLE001
            self._io.emit_event(
                ProtocolMessage.build_standalone_error("INVALID_MESSAGE", str(exc)).to_dict()
            )
            return
        try:
            self._dispatch(request)
        except Exception as exc:  # noqa: BLE001
            self._emit(
                build_error_signal(
                    request=request,
                    code="REQUEST_FAILED",
                    message=str(exc),
                    recoverable=True,
                )
            )

    def shutdown(self) -> None:
        """Cancel in-flight runs, fail pending tool execs, and join run workers."""

        with self._lock:
            active_runs = list(self._active_runs.values())
        for active_run in active_runs:
            active_run.cancellation.cancel()
        self._pending.fail_all("Orchestrator is shutting down.")
        for active_run in active_runs:
            active_run.thread.join(timeout=5.0)

    def _dispatch(self, request: ProtocolMessage) -> None:
        """Route one request to its handler based on the protocol type."""

        handlers = {
            "request.backend.status_check": self._handle_status_check,
            "request.session.create": self._handle_session_create,
            "request.run.message": self._handle_run_message,
            "request.run.stop": self._handle_run_stop,
            "request.session.stop": self._handle_session_stop,
            "request.secret.set": self._handle_secret_set,
            "request.secret.status": self._handle_secret_status,
            "request.tool.confirm": self._handle_tool_confirm,
            "request.tool.exec": self._handle_tool_exec,
        }
        handler = handlers.get(request.type)
        if handler is None:
            self._emit(
                build_error_signal(
                    request=request,
                    code="NOT_IMPLEMENTED",
                    message=f"Request type '{request.type}' is not implemented yet.",
                    recoverable=True,
                )
            )
            return
        handler(request)

    def _emit(self, message: ProtocolMessage) -> None:
        """Push one control message onto the output plane."""

        self._io.emit_event(message.to_dict())

    # -- Fast, runtime-independent requests -------------------------------------

    def _handle_status_check(self, request: ProtocolMessage) -> None:
        """Confirm the orchestration layer is alive and ready."""

        self._emit(build_signal_accepted(request))
        self._emit(build_backend_status_event(request, status="ready"))

    def _handle_session_create(self, request: ProtocolMessage) -> None:
        """Create one new session."""

        session_config = request.data.get("session_config")
        if session_config is not None and not isinstance(session_config, dict):
            self._reject(request, "Field 'session_config' must be an object when provided.")
            return

        title = str(request.data.get("title") or "New Session")
        session = self._ctx.session_service.create_session(
            title=title,
            session_config=session_config,
        )
        self._emit(
            build_signal_accepted(request, session_id=session.session_id, summary="Session created.")
        )
        self._emit(
            build_session_status_event(request, session_id=session.session_id, status="created")
        )

    def _handle_session_stop(self, request: ProtocolMessage) -> None:
        """Stop a session, cancelling any run still active on it."""

        session_id = request.session_id or request.data.get("session_id")
        if not session_id:
            self._reject(request, "A session_id is required to stop a session.")
            return

        self._cancel_active_run(str(session_id))
        try:
            self._ctx.session_service.touch_session(str(session_id), status="stopped")
        except RuntimeError as exc:
            self._reject(request, str(exc), code="REQUEST_FAILED")
            return

        self._emit(
            build_signal_accepted(request, session_id=str(session_id), summary="Session stopped.")
        )
        self._emit(
            build_session_status_event(request, session_id=str(session_id), status="stopped")
        )

    def _handle_secret_set(self, request: ProtocolMessage) -> None:
        """Store or clear a model-provider secret in the in-memory secret store."""

        secret_name = str(request.data.get("secret_name") or DEFAULT_SECRET_NAME)
        value = request.data.get("value")
        if value is not None and not isinstance(value, str):
            self._reject(request, "Field 'value' must be a string or null.")
            return

        if isinstance(value, str) and value.strip():
            self._ctx.secret_store.set_secret(secret_name, value.strip())
            summary = "Secret stored."
        else:
            self._ctx.secret_store.clear_secret(secret_name)
            summary = "Secret cleared."

        self._emit(build_signal_accepted(request, summary=summary))
        self._emit(
            build_secret_status_event(
                request,
                secret_name=secret_name,
                is_set=self._ctx.secret_store.has_secret(secret_name),
                masked=self._ctx.secret_store.get_masked_secret(secret_name),
            )
        )

    def _handle_secret_status(self, request: ProtocolMessage) -> None:
        """Report whether a named secret is available, adopting one from the env."""

        secret_name = str(request.data.get("secret_name") or DEFAULT_SECRET_NAME)
        load_secret_from_environment(self._ctx.secret_store, secret_name)

        self._emit(build_signal_accepted(request, summary="Secret status."))
        self._emit(
            build_secret_status_event(
                request,
                secret_name=secret_name,
                is_set=self._ctx.secret_store.has_secret(secret_name),
                masked=self._ctx.secret_store.get_masked_secret(secret_name),
            )
        )

    def _handle_tool_confirm(self, request: ProtocolMessage) -> None:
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

    def _handle_run_stop(self, request: ProtocolMessage) -> None:
        """Interrupt the active run for one session.

        Serviced on the dispatch loop (emergency plane), so it fires the run's
        `CancellationToken` while the run is still executing. The token both unwinds
        the run loop and lets any live shell subprocess be killed at once.
        """

        session_id = request.session_id or request.data.get("session_id")
        if not session_id:
            self._reject(request, "A session_id is required to stop a run.")
            return

        session_id = str(session_id)
        with self._lock:
            active_run = self._active_runs.get(session_id)

        stored_run = self._ctx.run_service.get_active_run(session_id)
        if active_run is not None and active_run.thread.is_alive():
            active_run.cancellation.cancel()
            self._emit(
                build_signal_accepted(
                    request,
                    session_id=session_id,
                    run_id=stored_run.run_id if stored_run else None,
                    summary="Run interrupt requested.",
                )
            )
            return

        if stored_run is not None:
            self._ctx.run_service.interrupt_run(stored_run.run_id)
            self._emit(
                build_signal_accepted(
                    request,
                    session_id=session_id,
                    run_id=stored_run.run_id,
                    summary="Run interrupted.",
                )
            )
            self._emit(
                build_run_status_event(
                    request,
                    session_id=session_id,
                    run_id=stored_run.run_id,
                    status="interrupted",
                )
            )
            return

        self._reject(request, "No active run exists for the requested session.")

    def _handle_run_message(self, request: ProtocolMessage) -> None:
        """Accept one conversation turn and run it on a dedicated worker thread."""

        content = request.data.get("content")
        if not isinstance(content, str) or not content.strip():
            self._reject(request, "Field 'content' must be a non-empty string.")
            return

        session_config = request.data.get("session_config")
        if session_config is not None and not isinstance(session_config, dict):
            self._reject(request, "Field 'session_config' must be an object when provided.")
            return

        session_id = request.session_id or request.data.get("session_id")

        if session_id:
            with self._lock:
                active_run = self._active_runs.get(str(session_id))
            if active_run is not None and active_run.thread.is_alive():
                stored_run = self._ctx.run_service.get_active_run(str(session_id))
                self._emit(
                    build_busy_signal(
                        request,
                        session_id=str(session_id),
                        active_run_id=stored_run.run_id if stored_run else None,
                    )
                )
                return

        created_session = False
        try:
            if session_id:
                self._ctx.session_service.get_session(str(session_id))
                if session_config:
                    self._ctx.session_service.update_session_config(str(session_id), session_config)
            else:
                title = str(request.data.get("title") or content.strip()[:40] or "New Session")
                session = self._ctx.session_service.create_session(
                    title=title,
                    session_config=session_config,
                )
                session_id = session.session_id
                created_session = True
        except (SessionConfigurationError, RuntimeError) as exc:
            self._reject(request, str(exc), code="REQUEST_FAILED")
            return

        session_id = str(session_id)
        self._emit(build_signal_accepted(request, session_id=session_id, summary="Run accepted."))
        if created_session:
            self._emit(
                build_session_status_event(request, session_id=session_id, status="created")
            )

        cancellation = CancellationToken()
        worker = threading.Thread(
            target=self._execute_run,
            args=(request, session_id, content, session_config, cancellation),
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
        request: ProtocolMessage,
        session_id: str,
        content: str,
        session_config: dict[str, object] | None,
        cancellation: CancellationToken,
    ) -> None:
        """Run one conversation turn to completion on a worker thread."""

        event_sink = GatewayEventSink(request, self._io)
        try:
            session = self._ctx.session_service.get_session(session_id)
            if _should_run_initial_triage(session, session_config):
                self._run_initial_triage(request, session_id, content, event_sink)

            result = self._ctx.runtime.run_message_with_config(
                session_id=session_id,
                user_message=content,
                session_config=session_config,
                event_sink=event_sink,
                cancellation=cancellation,
                request_id=request.request_id,
            )

            updated_session = self._ctx.session_service.get_session(result.session_id)
            if result.status == "interrupted":
                event_sink.emit_control_message(
                    build_session_updated_event(
                        request,
                        session_id=result.session_id,
                        title=updated_session.title,
                        session_config=updated_session.session_config,
                        session_metadata=result.session_metadata,
                        title_source="backend",
                    )
                )
                event_sink.emit_control_message(
                    build_run_response_event(
                        request,
                        session_id=result.session_id,
                        run_id=result.run_id,
                        content=result.response_text,
                        mode="interrupted",
                    )
                )
                return

            event_sink.emit_control_message(
                build_run_status_event(
                    request,
                    session_id=result.session_id,
                    run_id=result.run_id,
                    status="completed",
                )
            )
            event_sink.emit_control_message(
                build_session_updated_event(
                    request,
                    session_id=result.session_id,
                    title=updated_session.title,
                    session_config=updated_session.session_config,
                    session_metadata=result.session_metadata,
                    title_source="backend",
                )
            )
            event_sink.emit_control_message(
                build_run_response_event(
                    request,
                    session_id=result.session_id,
                    run_id=result.run_id,
                    content=result.response_text,
                )
            )
        except (SessionConfigurationError, RuntimeError) as exc:
            event_sink.emit_control_message(
                build_error_signal(
                    request=request,
                    code="REQUEST_FAILED",
                    message=str(exc),
                    recoverable=True,
                )
            )
        except Exception as exc:  # noqa: BLE001
            event_sink.emit_control_message(
                build_error_signal(
                    request=request,
                    code="REQUEST_FAILED",
                    message=str(exc),
                    recoverable=True,
                )
            )
        finally:
            with self._lock:
                self._active_runs.pop(session_id, None)
                if request.request_id:
                    self._run_tokens.pop(request.request_id, None)

    # -- Tool execution (inversion) ---------------------------------------------

    def _handle_tool_exec(self, request: ProtocolMessage) -> None:
        """Run one runtime-requested tool on a dedicated executor thread.

        The executor is its own thread so the dispatch loop is never blocked by
        tool work — an emergency stop can still land while a shell command runs.
        """

        worker = threading.Thread(
            target=self._execute_tool,
            args=(request,),
            name="aiix-tool-exec",
            daemon=True,
        )
        worker.start()

    def _execute_tool(self, request: ProtocolMessage) -> None:
        """Execute one tool for a `request.tool.exec` and resolve its waiter."""

        data = request.data
        exec_id = str(data.get("exec_id") or "")
        tool_name = str(data.get("tool_name") or "")
        tool_call_id = str(data.get("tool_call_id") or "")
        arguments = data.get("arguments")
        if not isinstance(arguments, dict):
            arguments = {}
        stream_id = data.get("stream_id")
        session_id = request.session_id or ""
        run_id = request.run_id or ""

        # A fresh sink bound to the parent request correlates stream frames (and
        # any nested subagent events) back to the originating run.
        sink = GatewayEventSink(request, self._io)
        token = self._run_tokens.get(request.request_id) if request.request_id else None

        session_config: dict[str, object] | None = None
        try:
            session_config = self._ctx.session_service.get_session(session_id).session_config
        except Exception:  # noqa: BLE001
            session_config = None

        exec_ref = ToolExecRequest(
            tool_call_id=tool_call_id,
            tool_name=tool_name,
            arguments=arguments,
            session_id=session_id,
            run_id=run_id,
            stream_id=stream_id if isinstance(stream_id, str) else None,
            request_id=request.request_id,
        )
        context = ToolExecutionContext(
            tool_call_id=tool_call_id,
            stream_id=exec_ref.stream_id,
            emit_stream=lambda channel, content: sink.on_tool_stream(exec_ref, channel, content),
            event_sink=sink,
            session_id=session_id,
            run_id=run_id,
            session_config=session_config,
            cancellation=token,
            request_id=request.request_id,
        )
        try:
            result = self._exec_tools.call(tool_name, arguments, context)
        except Exception as exc:  # noqa: BLE001
            result = ToolResult(tool_name=tool_name or "tool", success=False, error=str(exc))
        self._pending.resolve(exec_id, result)

    def _run_initial_triage(
        self,
        request: ProtocolMessage,
        session_id: str,
        content: str,
        event_sink: GatewayEventSink,
    ) -> None:
        """Classify a new session and emit the resulting metadata update."""

        session = self._ctx.session_service.get_session(session_id)
        triage_decision = self._ctx.triage_service.triage_first_message(
            user_message=content,
            session_config=session.session_config,
        )
        session = self._ctx.session_service.apply_triage_result(
            session_id=session_id,
            title=triage_decision.session_title,
            triage_config={
                "agent_category": triage_decision.category,
                "instruction_names": triage_decision.instruction_names,
            },
        )
        event_sink.emit_control_message(
            build_session_updated_event(
                request,
                session_id=session_id,
                title=session.title,
                session_config=session.session_config,
                session_metadata=session.session_metadata,
                title_source="triage",
            )
        )

    # -- Helpers ----------------------------------------------------------------

    def _cancel_active_run(self, session_id: str) -> None:
        """Signal cancellation for a session's live run worker if one exists."""

        with self._lock:
            active_run = self._active_runs.get(session_id)
        if active_run is not None and active_run.thread.is_alive():
            active_run.cancellation.cancel()

    def _reject(
        self,
        request: ProtocolMessage,
        message: str,
        code: str = "INVALID_REQUEST",
    ) -> None:
        """Send one recoverable error signal for a rejected request."""

        self._emit(build_error_signal(request=request, code=code, message=message, recoverable=True))


def _should_run_initial_triage(
    session,
    incoming_session_config: dict[str, object] | None,
) -> bool:
    """Return whether the orchestrator should classify the session before first run.

    Triage runs only once per session unless a future explicit change-agent command
    resets the classification. An explicit profile or instruction chain from the
    caller is respected instead of triaging.
    """

    if not hasattr(session, "session_config"):
        return False

    session_config = session.session_config
    if isinstance(session_config, dict):
        existing_category = session_config.get("agent_category")
        if isinstance(existing_category, str) and existing_category.strip():
            return False

    if not isinstance(incoming_session_config, dict):
        return True

    explicit_category = incoming_session_config.get("agent_category")
    if isinstance(explicit_category, str) and explicit_category.strip():
        return False

    explicit_instruction_names = incoming_session_config.get("instruction_names")
    if isinstance(explicit_instruction_names, list) and any(
        isinstance(item, str) and item.strip() for item in explicit_instruction_names
    ):
        return False

    return True
