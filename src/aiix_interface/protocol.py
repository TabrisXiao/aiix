"""The interface-protocol layer: the shared core for the CLI and TUI frontends.

This layer owns everything a frontend needs to talk to the backend's always-on
`ApplicationCore`, minus presentation:

- launching and terminating the backend subprocess
- speaking the framed stdio protocol (a *pure protocol client* — the only backend
  imports allowed are the shared wire-format helpers)
- a reader thread that keeps the frontend responsive: the frontend can send a new
  message or an interrupt while a run is still streaming
- request correlation and session/run state (blocking handshakes, non-blocking
  chat, busy/active-run tracking)
- customizable configuration (see `InterfaceConfig`)

A frontend supplies an `InterfaceObserver` and calls the action methods. The layer
delivers backend traffic to the observer as it arrives; the observer decides how to
present it. The plain-text CLI renders it as text; a rendered TUI renders it as
widgets. Neither owns transport or correlation — that lives here, once.
"""

from __future__ import annotations

import subprocess
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from aiix.boundary.stdio_transport import (
    JSON_CONTENT_TYPE,
    TEXT_CONTENT_TYPE,
    parse_json_frame,
    parse_text_frame,
    read_frame,
    write_json_frame,
)
from aiix.domain.protocol import new_message_id, utc_now_iso

from aiix_interface.commands import (
    CommandContext,
    CommandHandler,
    InterfaceResponse,
    InternalCommand,
    build_default_registry,
    command_response,
    conversation_response,
    error_response,
    run_terminal_command,
)
from aiix_interface.config import InterfaceConfig
from aiix_interface.io import InterfaceIO
from aiix_interface.secrets import (
    InMemorySecretStore,
    SecretStore,
    SecretStoreError,
    resolve_secret_store,
)

SCHEMA_VERSION = "0.1"

# Terminal message types for an in-flight chat request.
_CHAT_TERMINALS = {"event.run.response", "signal.busy", "signal.error"}


class InterfaceError(RuntimeError):
    """Raised when the interface layer cannot complete a backend operation."""


@dataclass
class _PendingRequest:
    """Correlate a blocking request with replies read on the reader thread."""

    stop_when: Callable[[dict[str, Any]], bool]
    messages: list[dict[str, Any]] = field(default_factory=list)
    done: threading.Event = field(default_factory=threading.Event)
    error: str | None = None


class InterfaceProtocol:
    """Drive one backend session for a frontend, transport and state included."""

    def __init__(
        self,
        config: InterfaceConfig,
        io: InterfaceIO | None = None,
        secret_store: SecretStore | None = None,
    ) -> None:
        """Store configuration, the I/O conduit, and the secret store.

        Everything the protocol prints or reads goes through `io`: outputs are
        pushed onto its output queue and input is read from its input queue. The
        secret store persists the API key in the OS credential vault so it loads
        automatically on later runs. Tests may inject an in-memory store.
        """

        self._config = config
        self._io = io or InterfaceIO()
        if secret_store is not None:
            self._secret_store: SecretStore = secret_store
        elif config.use_credential_store:
            self._secret_store = resolve_secret_store()
        else:
            self._secret_store = InMemorySecretStore()
        self._process: subprocess.Popen[bytes] | None = None
        self._session_id: str | None = None
        self._commands = build_default_registry()

        self._reader_thread: threading.Thread | None = None
        self._state_lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._pending: dict[str, _PendingRequest] = {}
        self._inflight: dict[str, dict[str, Any]] = {}
        self._active_run_request_id: str | None = None
        self._stopping = False

    # -- Configuration ----------------------------------------------------------

    @property
    def io(self) -> InterfaceIO:
        """Return the I/O conduit the protocol prints to and reads from."""

        return self._io

    @property
    def config(self) -> InterfaceConfig:
        """Return the configuration this layer was built with."""

        return self._config

    @property
    def session_id(self) -> str | None:
        """Return the active backend session id, once one is created."""

        return self._session_id

    @property
    def active_run_request_id(self) -> str | None:
        """Return the request id of the run the backend has accepted, if any."""

        with self._state_lock:
            return self._active_run_request_id

    # -- Backend lifecycle ------------------------------------------------------

    def start(self) -> None:
        """Ensure the workspace exists, then launch the backend and reader thread.

        Creating the `.aiix` workspace before launch means the backend already has
        its sessions/temp folders, and its data root (set via the environment)
        points inside the workspace.
        """

        self._config.ensure_workspace()
        self._process = subprocess.Popen(
            self._config.backend_command,
            cwd=str(self._config.backend_cwd),
            env=self._config.build_backend_env(),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        self._reader_thread = threading.Thread(
            target=self._reader_loop,
            name="aiix-interface-reader",
            daemon=True,
        )
        self._reader_thread.start()

    def stop(self) -> None:
        """Stop the session and terminate the backend cleanly."""

        if self._process is None:
            return

        self._stopping = True
        if self._session_id:
            try:
                self.stop_session()
            except Exception:
                # Shutdown should proceed even if the stop request fails.
                pass

        self._process.terminate()
        try:
            self._process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self._process.kill()
            self._process.wait(timeout=5)

        if self._reader_thread is not None:
            self._reader_thread.join(timeout=5)

    def is_running(self) -> bool:
        """Return whether the backend process is currently alive."""

        return self._process is not None and self._process.poll() is None

    def reinitialize_workspace(self) -> dict[str, Any]:
        """Recreate the `.aiix` workspace, resetting config.json to the initial one.

        Backs the `/reinit` command: missing folders are recreated and config.json
        is rewritten from the bundled initial config. Existing session data under
        `sessions/` is left untouched.
        """

        return self._config.ensure_workspace(force=True)

    # -- Actions ----------------------------------------------------------------

    def check_status(self) -> None:
        """Verify the backend process is alive and ready (blocking)."""

        self._request(
            "request.backend.status_check",
            {},
            stop_when=lambda message: message["type"] == "event.backend.status",
        )

    def create_session(self) -> str:
        """Create one backend session and remember its id (blocking).

        If no explicit key was configured, a key stored in the OS credential
        vault is adopted here so it seeds the backend automatically — the user
        does not re-enter it on every launch.
        """

        if self._config.api_key is None:
            stored_key = self.load_stored_api_key()
            if stored_key:
                self._config.api_key = stored_key

        messages = self._request(
            "request.session.create",
            {
                "title": self._config.session_title,
                "session_config": self._config.build_session_config(),
            },
            stop_when=lambda message: message["type"] in {"event.session.status", "signal.error"},
        )
        accepted = self._find(messages, "signal.accepted")
        session_id = accepted.get("session_id")
        if not isinstance(session_id, str) or not session_id:
            raise InterfaceError("Backend did not return a session_id for session creation.")
        self._session_id = session_id
        return session_id

    def send_message(self, content: str) -> str:
        """Send one chat message without blocking; return its request id.

        The observer presents the streamed activity and the final reply as they
        arrive, so the frontend's input path stays free for another message or an
        interrupt while the run is still executing.
        """

        if not self._session_id:
            raise InterfaceError("No active session exists.")

        request = self._build_request(
            "request.run.message",
            {"content": content},
            session_id=self._session_id,
        )
        request_id = str(request["request_id"])
        with self._state_lock:
            self._inflight[request_id] = {"session_id": self._session_id}
        self._write_request(request)
        return request_id

    def interrupt_run(self) -> None:
        """Ask the backend to interrupt the active run (fire-and-forget)."""

        if not self._session_id:
            return
        request = self._build_request(
            "request.run.stop",
            {"session_id": self._session_id},
            session_id=self._session_id,
        )
        self._write_request(request)

    def stop_session(self) -> list[dict[str, Any]]:
        """Stop the current backend session (blocking)."""

        if not self._session_id:
            return []
        return self._request(
            "request.session.stop",
            {"session_id": self._session_id},
            stop_when=lambda message: message["type"] in {"event.session.status", "signal.error"},
            session_id=self._session_id,
        )

    def set_secret(
        self,
        value: str,
        secret_name: str | None = None,
        persist: bool = True,
    ) -> dict[str, Any]:
        """Store (or clear, when empty) the model API key (blocking).

        By default the value is also persisted to the OS credential vault so it
        auto-loads on later runs; a new value overwrites the stored one. The
        returned status includes `persisted` and `store` so a frontend can tell
        the user where the key was saved.
        """

        name = secret_name or self._config.secret_name
        normalized = value.strip()

        persisted = False
        if persist:
            persisted = self._persist_secret(name, normalized)

        # Keep the in-session key in sync so a later session creation reuses it.
        self._config.api_key = normalized or None

        data: dict[str, Any] = {"value": value}
        if secret_name:
            data["secret_name"] = secret_name
        messages = self._request(
            "request.secret.set",
            data,
            stop_when=lambda message: message["type"] in {"event.secret.status", "signal.error"},
        )
        status = self._secret_status(messages)
        status["persisted"] = persisted
        status["store"] = self._secret_store.label
        return status

    def load_stored_api_key(self) -> str | None:
        """Return the API key saved in the OS credential vault, if any."""

        try:
            return self._secret_store.get_secret(
                self._config.credential_service,
                self._config.secret_name,
            )
        except SecretStoreError:
            return None

    def has_stored_api_key(self) -> bool:
        """Return whether a persisted API key is available to auto-load."""

        return bool(self.load_stored_api_key())

    @property
    def secret_store_label(self) -> str:
        """Return a human-readable name for the active secret store."""

        return self._secret_store.label

    @property
    def secret_store_is_persistent(self) -> bool:
        """Return whether the active secret store survives across runs."""

        return bool(getattr(self._secret_store, "is_persistent", False))

    def _persist_secret(self, name: str, normalized_value: str) -> bool:
        """Write or delete the key in the OS vault; return whether it persisted."""

        try:
            if normalized_value:
                self._secret_store.set_secret(
                    self._config.credential_service, name, normalized_value
                )
                return True
            self._secret_store.delete_secret(self._config.credential_service, name)
            return False
        except SecretStoreError:
            return False

    def refresh_secret_status(self, secret_name: str | None = None) -> dict[str, Any]:
        """Ask the backend to load any available key and report its status (blocking)."""

        data: dict[str, Any] = {}
        if secret_name:
            data["secret_name"] = secret_name
        messages = self._request(
            "request.secret.status",
            data,
            stop_when=lambda message: message["type"] in {"event.secret.status", "signal.error"},
        )
        return self._secret_status(messages)

    # -- Input handling ---------------------------------------------------------

    def feed_input(self, text: str) -> None:
        """Push one input line onto the I/O input queue for the protocol to read."""

        self._io.put_input(text)

    def process_next_input(self, timeout: float | None = None) -> InterfaceResponse | None:
        """Read the next input line from the I/O queue and handle it.

        Returns the structured result (also pushed to the output queue), or None
        at end-of-input. With `timeout` set, raises `queue.Empty` when the wait
        expires so a caller can poll. This is the "protocol reads input from the IO
        object" path; a frontend feeds the queue (`feed_input` / `io.put_input`)
        from another thread so input can keep arriving while this drains it.
        """

        text = self._io.read_input(timeout=timeout)
        if text is None:
            return None
        return self.handle_input(text)

    def handle_input(self, text: str) -> InterfaceResponse:
        """Parse one line of input, act on it, and emit the structured result.

        Classification by leading symbol:
        - no prefix -> a conversation message sent to the application core
        - `/`       -> an internal command (executed, or `UNKNOWN_COMMAND`)
        - `!`       -> a terminal command run in the local shell
        - `//`/`!!` -> an escape: a literal message starting with `/` or `!`

        The result is pushed onto the I/O output queue and also returned. A
        conversation result is only an acknowledgement — the assistant reply
        arrives later as backend events on the same queue.
        """

        response = self._classify_and_dispatch(text)
        self._io.emit_response(response.to_dict())
        return response

    def _classify_and_dispatch(self, text: str) -> InterfaceResponse:
        """Classify one input line and dispatch it to the right handler."""

        stripped = text.strip()
        if not stripped:
            return error_response(text, "Empty input.", code="EMPTY_INPUT")

        if stripped.startswith("//") or stripped.startswith("!!"):
            return self._dispatch_conversation(text, stripped[1:])
        if stripped.startswith("/"):
            return self._dispatch_internal_command(text, stripped[1:])
        if stripped.startswith("!"):
            return run_terminal_command(text, stripped[1:].strip())
        return self._dispatch_conversation(text, stripped)

    def register_command(self, name: str, handler: CommandHandler, summary: str = "") -> None:
        """Register (or override) an internal command a frontend adds."""

        self._commands.register(name, handler, summary)

    def list_commands(self) -> list[InternalCommand]:
        """Return the registered internal commands in stable order."""

        return self._commands.all()

    def _dispatch_conversation(self, raw_input: str, content: str) -> InterfaceResponse:
        """Send one message to the core and acknowledge it."""

        try:
            request_id = self.send_message(content)
        except InterfaceError as exc:
            return error_response(raw_input, str(exc), code="SEND_FAILED")
        return conversation_response(raw_input, request_id, self._session_id)

    def _dispatch_internal_command(self, raw_input: str, body: str) -> InterfaceResponse:
        """Resolve and run one `/` command, or report that it does not exist."""

        parts = body.split(maxsplit=1)
        name = parts[0].lower() if parts else ""
        argument = parts[1] if len(parts) > 1 else ""

        command = self._commands.get(name)
        if command is None:
            return error_response(
                raw_input,
                f"Unknown command: /{name}. Type /help for a list.",
                code="UNKNOWN_COMMAND",
            )

        context = CommandContext(
            protocol=self,
            name=name,
            argument=argument,
            raw_input=raw_input,
        )
        try:
            return command.handler(context)
        except InterfaceError as exc:
            return error_response(raw_input, str(exc), code="COMMAND_FAILED")

    # -- Run state --------------------------------------------------------------

    def has_active_work(self) -> bool:
        """Return whether a chat request is still awaiting a terminal reply."""

        with self._state_lock:
            return bool(self._inflight)

    def drain(self, timeout: float | None = None) -> bool:
        """Wait until in-flight chat requests finish so batch runs complete."""

        limit = self._config.drain_timeout if timeout is None else timeout
        deadline = time.monotonic() + limit
        while time.monotonic() < deadline:
            if not self.has_active_work():
                return True
            time.sleep(0.05)
        return not self.has_active_work()

    # -- Transport internals ----------------------------------------------------

    def _request(
        self,
        request_type: str,
        data: dict[str, Any],
        stop_when: Callable[[dict[str, Any]], bool],
        session_id: str | None = None,
        timeout: float | None = None,
    ) -> list[dict[str, Any]]:
        """Send one request and block until the reader collects a matching reply."""

        request = self._build_request(request_type, data, session_id)
        request_id = str(request["request_id"])
        pending = _PendingRequest(stop_when=stop_when)
        with self._state_lock:
            self._pending[request_id] = pending

        self._write_request(request)

        wait_timeout = self._config.request_timeout if timeout is None else timeout
        if not pending.done.wait(timeout=wait_timeout):
            with self._state_lock:
                self._pending.pop(request_id, None)
            raise InterfaceError(f"Timed out waiting for a reply to {request_type}.")

        with self._state_lock:
            self._pending.pop(request_id, None)
        if pending.error is not None:
            raise InterfaceError(pending.error)
        return pending.messages

    def _build_request(
        self,
        request_type: str,
        data: dict[str, Any],
        session_id: str | None = None,
    ) -> dict[str, Any]:
        """Build one protocol request envelope with a fresh request id."""

        request: dict[str, Any] = {
            "schema_version": SCHEMA_VERSION,
            "type": request_type,
            "id": new_message_id("ui"),
            "timestamp": utc_now_iso(),
            "direction": "ui_to_backend",
            "request_id": new_message_id("req"),
            "data": {key: value for key, value in data.items() if value is not None},
        }
        if session_id:
            request["session_id"] = session_id
        return request

    def _write_request(self, request: dict[str, Any]) -> None:
        """Emit the request to the I/O queue and write it under the write lock."""

        if self._process is None or self._process.stdin is None:
            raise InterfaceError("Backend process is not running.")

        self._io.emit_request(request)
        with self._write_lock:
            try:
                write_json_frame(self._process.stdin, request)
            except (BrokenPipeError, ValueError, OSError) as exc:
                raise InterfaceError(f"Could not send request to backend: {exc}") from exc

    def _reader_loop(self) -> None:
        """Continuously read backend frames and dispatch them off the input path."""

        if self._process is None or self._process.stdout is None:
            return

        stdout = self._process.stdout
        while True:
            try:
                frame = read_frame(stdout)
            except Exception:
                break
            if frame is None:
                break

            try:
                if frame.content_type == JSON_CONTENT_TYPE:
                    self._on_control_message(parse_json_frame(frame))
                elif frame.content_type == TEXT_CONTENT_TYPE:
                    self._io.emit_stream(frame.headers, parse_text_frame(frame))
            except Exception:
                # One malformed frame must not kill the reader.
                continue

        self._on_reader_stopped()

    def _on_control_message(self, message: dict[str, Any]) -> None:
        """Emit one message to the output queue, then release any blocking waiter.

        The event is enqueued *before* a blocking request's `done` event is set, so
        that when a synchronous caller (e.g. `check_status`) returns and the main
        thread enqueues its own follow-up output, this message is already ahead of
        it in the single output queue — the consumer then renders them in order.
        """

        request_id = message.get("request_id")
        pending: _PendingRequest | None = None
        is_chat = False
        if isinstance(request_id, str):
            with self._state_lock:
                pending = self._pending.get(request_id)
                is_chat = request_id in self._inflight
            if pending is not None:
                pending.messages.append(message)

        self._io.emit_event(message)

        # Clear chat state only after the event is queued, so a run's terminal
        # reply is on the output queue before `has_active_work()` reports idle.
        if isinstance(request_id, str) and is_chat:
            self._update_chat_state(request_id, message)

        if pending is not None:
            if message["type"] == "signal.error":
                pending.error = str(
                    message.get("data", {}).get("message", "Unknown backend error.")
                )
                pending.done.set()
            elif pending.stop_when(message):
                pending.done.set()

    def _update_chat_state(self, request_id: str, message: dict[str, Any]) -> None:
        """Track when an accepted chat run starts and when the turn ends."""

        message_type = str(message.get("type", ""))
        with self._state_lock:
            if message_type == "signal.accepted":
                self._active_run_request_id = request_id
            elif message_type in _CHAT_TERMINALS:
                self._inflight.pop(request_id, None)
                if self._active_run_request_id == request_id:
                    self._active_run_request_id = None

    def _on_reader_stopped(self) -> None:
        """Fail any waiters and notify the observer when the stream closes."""

        with self._state_lock:
            pending_requests = list(self._pending.values())
            self._inflight.clear()
            self._active_run_request_id = None
        for pending in pending_requests:
            if not pending.done.is_set():
                pending.error = "Backend process exited unexpectedly."
                pending.done.set()
        if not self._stopping:
            self._io.emit_closed()

    @staticmethod
    def _secret_status(messages: list[dict[str, Any]]) -> dict[str, Any]:
        """Extract secret status fields from an event.secret.status message."""

        event = InterfaceProtocol._find(messages, "event.secret.status")
        data = event.get("data", {})
        return {
            "secret_name": data.get("secret_name"),
            "is_set": bool(data.get("is_set")),
            "masked": data.get("masked"),
        }

    @staticmethod
    def _find(messages: list[dict[str, Any]], message_type: str) -> dict[str, Any]:
        """Return the first message of the requested type or raise a clear error."""

        for message in messages:
            if message["type"] == message_type:
                return message
        raise InterfaceError(f"Did not receive expected protocol message: {message_type}")
