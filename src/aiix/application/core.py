"""The always-on application core for the aiix backend.

The core is the communication center between clients and the agent runtime. It is
transport-agnostic: it receives already-parsed protocol requests through
`handle()` and pushes protocol messages back through an injected `OutputChannel`.
A boundary adapter (such as the stdio server) owns the wire format and simply
feeds requests in and writes frames out.

Why this exists
---------------
The earlier prototype ran every request to completion inline on the transport's
read loop. A `request.run.message` blocked that loop for the whole run, so the
backend could not read anything else until the run finished — no interrupt, no
status check, no second message. This realizes the shape the spec always
intended (an Interaction Service plus an Event Bus): the core keeps listening at
all times and offloads each run onto its own worker thread.

Concurrency model
-----------------
- `handle()` is called sequentially by the transport's single reader thread and
  must return quickly. Fast requests (status, secrets, session create/stop,
  interrupt) are serviced inline; a `request.run.message` is validated, accepted,
  and then handed to a dedicated worker thread.
- Each session may have at most one active run (matching the run-service rule). A
  second `request.run.message` for a busy session gets a `signal.busy` reply
  instead of being queued or rejected as an error.
- `request.run.stop` signals the run's `CancellationToken`; the worker unwinds at
  its next checkpoint and the runtime emits the interrupted status. Because stop
  is handled on the reader thread, it works while a run is mid-flight.
- Requests that do not touch the busy session's run (status checks, secret
  operations, creating other sessions) are serviced immediately in parallel with
  an active run. The `OutputChannel` is responsible for serializing writes so
  frames from the reader thread and worker threads never interleave.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass
from typing import Protocol

from aiix.bootstrap import ApplicationContext
from aiix.config.session_config import SessionConfigurationError
from aiix.domain.protocol import (
    ProtocolMessage,
    build_agent_inference_event,
    build_backend_status_event,
    build_busy_signal,
    build_error_signal,
    build_run_response_event,
    build_run_status_event,
    build_secret_status_event,
    build_session_status_event,
    build_session_updated_event,
    build_signal_accepted,
    build_subagent_completed_event,
    build_subagent_failed_event,
    build_subagent_started_event,
    build_tool_call_requested_event,
    build_tool_completed_event,
    build_tool_failed_event,
    build_tool_started_event,
)
from aiix.runtime.agent import (
    RuntimeEventSink,
    SubagentEventInfo,
    ToolApprovalDecision,
    ToolCallRequest,
)
from aiix.runtime.cancellation import CancellationToken
from aiix.runtime.tool_registry import ToolResult
from aiix.security.secret_store import DEFAULT_SECRET_NAME, load_secret_from_environment


class OutputChannel(Protocol):
    """Push protocol messages and stream chunks back toward the client.

    A boundary adapter implements this over its transport. Implementations must
    be safe to call from multiple threads at once, because the core services fast
    requests on the reader thread while run workers emit events concurrently.
    """

    def send_control(self, message: ProtocolMessage) -> None:
        """Write one control-plane protocol message."""

    def send_stream(self, headers: dict[str, str], content: str) -> None:
        """Write one stream-plane stdout/stderr chunk with the given headers."""


@dataclass(slots=True)
class _ActiveRun:
    """Track one in-flight run so it can be interrupted or awaited on shutdown."""

    thread: threading.Thread
    cancellation: CancellationToken


class CoreRuntimeEventSink(RuntimeEventSink):
    """Translate runtime events into protocol messages on the output channel.

    One sink instance is created per run and bound to that run's originating
    request for correlation. A run's shell tools stream stdout/stderr from helper
    threads, so this sink guards its sequence counter and writes with a lock to
    keep chunk ordering and control messages consistent.
    """

    def __init__(self, request: ProtocolMessage, output: OutputChannel) -> None:
        """Store the request correlation and output channel for this run."""

        self._request = request
        self._output = output
        self._sequence = 1
        self._lock = threading.Lock()

    def emit_control_message(self, message: ProtocolMessage) -> None:
        """Write one control-plane protocol message with a stable sequence number."""

        with self._lock:
            message.sequence = self._sequence
            self._sequence += 1
            self._output.send_control(message)

    def emit_stream_chunk(
        self,
        request: ToolCallRequest,
        channel: str,
        content: str,
    ) -> None:
        """Write one stream-plane stdout/stderr chunk frame."""

        with self._lock:
            headers = {
                "X-Stream-Id": request.stream_id or f"stream_{request.tool_call_id}",
                "X-Tool-Call-Id": request.tool_call_id,
                "X-Channel": channel,
                "X-Sequence": str(self._sequence),
                "X-Request-Id": str(self._request.request_id or ""),
                "X-Session-Id": request.session_id,
                "X-Run-Id": request.run_id,
            }
            self._sequence += 1
            self._output.send_stream(headers, content)

    def on_run_status(self, session_id: str, run_id: str, status: str) -> None:
        """Emit a run status event while the runtime is active."""

        self.emit_control_message(
            build_run_status_event(
                self._request,
                session_id=session_id,
                run_id=run_id,
                status=status,
            )
        )

    def on_agent_inference(
        self,
        session_id: str,
        run_id: str,
        phase: str,
        outcome: str | None = None,
    ) -> None:
        """Emit one agent inference lifecycle event."""

        self.emit_control_message(
            build_agent_inference_event(
                self._request,
                session_id=session_id,
                run_id=run_id,
                phase=phase,
                outcome=outcome,
            )
        )

    def on_tool_call_requested(self, request: ToolCallRequest) -> None:
        """Emit one event describing the model's requested tool call."""

        self.emit_control_message(
            build_tool_call_requested_event(
                self._request,
                session_id=request.session_id,
                run_id=request.run_id,
                tool_call_id=request.tool_call_id,
                tool_name=request.tool_name,
                arguments=request.arguments,
                agent_message=request.agent_message,
                requires_confirmation=request.requires_confirmation,
                confirmation_options=request.confirmation_options,
            )
        )

    def await_tool_confirmation(self, request: ToolCallRequest) -> ToolApprovalDecision:
        """Return a placeholder decision until interactive confirmation is implemented."""

        _ = request
        return ToolApprovalDecision(
            approved=False,
            message="Interactive tool confirmation is not implemented in the core yet.",
        )

    def on_tool_started(self, request: ToolCallRequest) -> None:
        """Emit one event describing a tool execution start."""

        self.emit_control_message(
            build_tool_started_event(
                self._request,
                session_id=request.session_id,
                run_id=request.run_id,
                tool_call_id=request.tool_call_id,
                tool_name=request.tool_name,
                stream_id=request.stream_id,
            )
        )

    def on_tool_stream(
        self,
        request: ToolCallRequest,
        channel: str,
        content: str,
    ) -> None:
        """Emit one stdout/stderr stream chunk for a running tool."""

        self.emit_stream_chunk(request, channel, content)

    def on_tool_completed(self, request: ToolCallRequest, result: ToolResult) -> None:
        """Emit one event describing a successful or completed tool execution."""

        self.emit_control_message(
            build_tool_completed_event(
                self._request,
                session_id=request.session_id,
                run_id=request.run_id,
                tool_call_id=request.tool_call_id,
                tool_name=request.tool_name,
                return_code=result.return_code,
                stream_id=request.stream_id,
            )
        )

    def on_tool_failed(self, request: ToolCallRequest, result: ToolResult) -> None:
        """Emit one event describing a failed tool execution."""

        self.emit_control_message(
            build_tool_failed_event(
                self._request,
                session_id=request.session_id,
                run_id=request.run_id,
                tool_call_id=request.tool_call_id,
                tool_name=request.tool_name,
                error=result.error or "Unknown tool failure.",
                stream_id=request.stream_id,
            )
        )

    def on_subagent_started(self, info: SubagentEventInfo) -> None:
        """Emit one event marking the start of a delegated subagent run."""

        self.emit_control_message(
            build_subagent_started_event(
                self._request,
                parent_session_id=info.parent_session_id,
                parent_run_id=info.parent_run_id,
                parent_tool_call_id=info.parent_tool_call_id,
                subagent_session_id=info.subagent_session_id,
                subagent_type=info.subagent_type,
                task=info.task,
            )
        )

    def on_subagent_completed(self, info: SubagentEventInfo) -> None:
        """Emit one event marking a completed delegated subagent run."""

        self.emit_control_message(
            build_subagent_completed_event(
                self._request,
                parent_session_id=info.parent_session_id,
                parent_run_id=info.parent_run_id,
                parent_tool_call_id=info.parent_tool_call_id,
                subagent_session_id=info.subagent_session_id,
                subagent_type=info.subagent_type,
                tool_calls=info.tool_calls,
                reference_count=info.reference_count,
                confidence=info.confidence,
            )
        )

    def on_subagent_failed(self, info: SubagentEventInfo) -> None:
        """Emit one event marking a failed delegated subagent run."""

        self.emit_control_message(
            build_subagent_failed_event(
                self._request,
                parent_session_id=info.parent_session_id,
                parent_run_id=info.parent_run_id,
                parent_tool_call_id=info.parent_tool_call_id,
                subagent_session_id=info.subagent_session_id,
                subagent_type=info.subagent_type,
                error=info.error or "Unknown subagent failure.",
            )
        )


class ApplicationCore:
    """Route protocol requests to services and the agent runtime concurrently.

    The core hosts the runtime and never blocks its caller: it answers fast
    requests inline and runs each conversation turn on its own worker thread, so
    it can keep accepting input — interrupts, status checks, other sessions —
    while a run is still going.
    """

    def __init__(self, context: ApplicationContext, output: OutputChannel) -> None:
        """Store the shared services and the output channel used for replies."""

        self._ctx = context
        self._output = output
        self._active_runs: dict[str, _ActiveRun] = {}
        self._lock = threading.Lock()

    def handle(self, request: ProtocolMessage) -> None:
        """Dispatch one incoming request, converting failures into error signals.

        This is the single entry point the transport calls per request. It must
        return promptly; only quick work runs here, while runs are offloaded to
        worker threads.
        """

        try:
            self._dispatch(request)
        except Exception as exc:  # noqa: BLE001
            self._output.send_control(
                build_error_signal(
                    request=request,
                    code="REQUEST_FAILED",
                    message=str(exc),
                    recoverable=True,
                )
            )

    def shutdown(self) -> None:
        """Cancel and join any in-flight runs so the process can exit cleanly."""

        with self._lock:
            active_runs = list(self._active_runs.values())
        for active_run in active_runs:
            active_run.cancellation.cancel()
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
        }
        handler = handlers.get(request.type)
        if handler is None:
            self._output.send_control(
                build_error_signal(
                    request=request,
                    code="NOT_IMPLEMENTED",
                    message=f"Request type '{request.type}' is not implemented yet.",
                    recoverable=True,
                )
            )
            return
        handler(request)

    # -- Fast, runtime-independent requests -------------------------------------

    def _handle_status_check(self, request: ProtocolMessage) -> None:
        """Confirm the backend is alive and ready."""

        self._output.send_control(build_signal_accepted(request))
        self._output.send_control(build_backend_status_event(request, status="ready"))

    def _handle_session_create(self, request: ProtocolMessage) -> None:
        """Create one new backend session."""

        session_config = request.data.get("session_config")
        if session_config is not None and not isinstance(session_config, dict):
            self._reject(request, "Field 'session_config' must be an object when provided.")
            return

        title = str(request.data.get("title") or "New Session")
        session = self._ctx.session_service.create_session(
            title=title,
            session_config=session_config,
        )
        self._output.send_control(
            build_signal_accepted(
                request,
                session_id=session.session_id,
                summary="Session created.",
            )
        )
        self._output.send_control(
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

        self._output.send_control(
            build_signal_accepted(request, session_id=str(session_id), summary="Session stopped.")
        )
        self._output.send_control(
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

        self._output.send_control(build_signal_accepted(request, summary=summary))
        self._output.send_control(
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
        # Adopt whatever key is already available in the environment (e.g. a shell
        # `OPENAI_API_KEY`) so a freshly launched client can start without asking
        # the user to re-enter a key they already have configured.
        load_secret_from_environment(self._ctx.secret_store, secret_name)

        self._output.send_control(build_signal_accepted(request, summary="Secret status."))
        self._output.send_control(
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

    def _handle_run_stop(self, request: ProtocolMessage) -> None:
        """Interrupt the active run for one session.

        Because this runs on the reader thread rather than the run worker, it can
        signal cancellation while a run is still executing. The worker emits the
        terminal `interrupted` run status as it unwinds.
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
            self._output.send_control(
                build_signal_accepted(
                    request,
                    session_id=session_id,
                    run_id=stored_run.run_id if stored_run else None,
                    summary="Run interrupt requested.",
                )
            )
            return

        if stored_run is not None:
            # No live worker owns this run (e.g. it was left active by a prior
            # process), so interrupt it directly and emit the terminal status.
            self._ctx.run_service.interrupt_run(stored_run.run_id)
            self._output.send_control(
                build_signal_accepted(
                    request,
                    session_id=session_id,
                    run_id=stored_run.run_id,
                    summary="Run interrupted.",
                )
            )
            self._output.send_control(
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

        # A session already running a turn is busy. Reply with a busy signal
        # rather than queueing or failing, so the client can surface the state.
        if session_id:
            with self._lock:
                active_run = self._active_runs.get(str(session_id))
            if active_run is not None and active_run.thread.is_alive():
                stored_run = self._ctx.run_service.get_active_run(str(session_id))
                self._output.send_control(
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
        self._output.send_control(
            build_signal_accepted(request, session_id=session_id, summary="Run accepted.")
        )
        if created_session:
            self._output.send_control(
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
            self._active_runs[session_id] = _ActiveRun(thread=worker, cancellation=cancellation)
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

        event_sink = CoreRuntimeEventSink(request, self._output)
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
            )

            updated_session = self._ctx.session_service.get_session(result.session_id)
            if result.status == "interrupted":
                # The runtime already emitted the interrupted run status while
                # unwinding; close out the request so a client waiting on this
                # turn does not hang.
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

    def _run_initial_triage(
        self,
        request: ProtocolMessage,
        session_id: str,
        content: str,
        event_sink: CoreRuntimeEventSink,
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

        self._output.send_control(
            build_error_signal(request=request, code=code, message=message, recoverable=True)
        )


def _should_run_initial_triage(
    session,
    incoming_session_config: dict[str, object] | None,
) -> bool:
    """Return whether the backend should classify the session before first run.

    Triage should happen only once per session unless a future explicit
    change-agent command resets the classification. If the caller already sent
    an explicit profile or instruction chain, the backend respects that choice.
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
