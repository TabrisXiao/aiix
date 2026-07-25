"""The frontend-side client for the orchestration layer's gateway conduit.

`GatewayClient` is the thin seam a frontend drives. It replaces the old
`InterfaceProtocol`: there is no subprocess and no transport anymore — the frontend
and the orchestrator share one in-process `EventBus`. The client's whole job is
to turn frontend intent into gateway **contract requests** (envelope dicts with
`source: "frontend"`) put on the IO input/emergency planes, and to expose the small
surface the command handlers and the CLI need. Rendering the orchestrator's output
is the frontend's separate concern (it drains the IO output plane).

Two request styles:

- **Non-blocking** (`send_message`, `interrupt_run`, `stop_session`, `set_secret`):
  the request is enqueued and the reply renders later as an event on the output
  plane. This is the normal interactive path.
- **Blocking** (`check_status`, `create_session`, `refresh_secret_status`): the
  client puts the request and then drains the output plane itself until the
  matching reply arrives. These are used only during **startup**, before the
  frontend's output-draining printer is running — never concurrently with it.

Input classification (`/command`, `!terminal`, plain text) is frontend-local
(`handle_input`); a plain message becomes a `request.run.message`, while commands
and terminal calls never touch the runtime.
"""

from __future__ import annotations

import threading
import time
from typing import Any, Callable

from aiix.domain.protocol import new_message_id
from aiix.orchestration.event_contract import (
    Empty,
    Event,
    EventType,
    Payload,
    RunMessage,
    SecretSet,
    SecretStatusRequest,
    SessionCreate,
    SessionConfigUpdate,
    Source,
    WorkspaceInit,
)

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
from aiix.orchestration.event_bus import EventBus

from aiix_interface.config import InterfaceConfig
from aiix_interface.secrets import (
    InMemorySecretStore,
    SecretStore,
    SecretStoreError,
    resolve_secret_store,
)

# Terminal event types for an in-flight chat request.
_CHAT_TERMINALS = {EventType.RUN_RESPONSE, EventType.BUSY, EventType.ERROR}


class InterfaceError(RuntimeError):
    """Raised when the client cannot complete a gateway operation."""


class GatewayClient:
    """Turn frontend intent into gateway contract requests over a shared IO."""

    def __init__(
        self,
        config: InterfaceConfig,
        bus: EventBus,
        secret_store: SecretStore | None = None,
    ) -> None:
        """Store configuration, the shared event bus, and the secret vault."""

        self._config = config
        self._bus = bus
        self._inflight: set[str] = set()
        self._inflight_lock = threading.Lock()
        if secret_store is not None:
            self._secret_store: SecretStore = secret_store
        elif config.use_credential_store:
            self._secret_store = resolve_secret_store()
        else:
            self._secret_store = InMemorySecretStore()
        self._session_id: str | None = None
        self._commands = build_default_registry()
        self._awaiting_model_selection = False

    # -- Configuration ----------------------------------------------------------

    @property
    def bus(self) -> EventBus:
        """Return the shared event bus this client feeds and the frontend drains."""

        return self._bus

    @property
    def config(self) -> InterfaceConfig:
        """Return the configuration this client was built with."""

        return self._config

    @property
    def session_id(self) -> str | None:
        """Return the active session id, once one is created."""

        return self._session_id

    @property
    def current_model(self) -> str:
        """Return the model selected for this frontend session."""

        return self._config.current_model

    def available_models(self) -> list[str]:
        """Return configured model names in display order."""

        return list(self._config.models)

    def begin_model_selection(self) -> None:
        """Treat the next plain input as a numbered model choice."""

        self._awaiting_model_selection = True

    def select_model(self, selector: str) -> dict[str, Any]:
        """Resolve a model number/name and ask the orchestrator to persist it."""

        if not self._session_id:
            raise InterfaceError("No active session exists.")
        if self.has_active_work():
            raise InterfaceError("Cannot change models while a run is active.")
        models = self.available_models()
        normalized = selector.strip()
        if normalized.isdigit():
            index = int(normalized)
            if index < 1 or index > len(models):
                raise InterfaceError(f"Model number must be between 1 and {len(models)}.")
            model = models[index - 1]
        elif normalized in self._config.models:
            model = normalized
        else:
            raise InterfaceError(f"Unknown model selection: {selector}.")

        backend = self._config.models[model]
        self._config.current_model = model
        self._config.credential_name = backend["credential_name"]
        self._config.session_config["model"] = model
        stored_key = self.load_stored_api_key()
        self._config.api_key = stored_key
        self._awaiting_model_selection = False
        self._bus.put_input(
            self._build_event(
                EventType.SESSION_CONFIG_UPDATE,
                SessionConfigUpdate(session_config={"model": model}),
                session_id=self._session_id,
            )
        )
        if stored_key:
            self._bus.put_input(
                self._build_event(
                    EventType.SECRET_SET,
                    SecretSet(value=stored_key, secret_name=backend["credential_name"]),
                )
            )
        return {
            "model": model,
            "adapter_type": backend["adapter_type"],
            "credential_name": backend["credential_name"],
        }

    # -- Actions ----------------------------------------------------------------

    def init_workspace(self, path: str | None = None) -> dict[str, Any]:
        """Establish the orchestrator's workspace (blocking; first startup step).

        The frontend has already written `<workspace>/config.json` (see
        `InterfaceConfig.ensure_workspace`); this tells the backend to create its
        runtime subfolders and load that `core` config. It must succeed before any
        other request: on failure the orchestrator reports the error and stops, and
        the raised `InterfaceError` should end startup here too.
        """

        workspace_path = path or str(self._config.workspace)
        events = self._request_blocking(
            self._build_event(EventType.WORKSPACE_INIT, WorkspaceInit(path=workspace_path)),
            stop_when=lambda event: event.type in {EventType.WORKSPACE_STATUS, EventType.ERROR},
        )
        status = self._find(events, EventType.WORKSPACE_STATUS)
        # `config.json` was prepared up front by `ensure_workspace` before the backend
        # started, so there is nothing to write here — the backend has just loaded it.
        return {
            "status": getattr(status.payload, "status", None),
            "root": getattr(status.payload, "root", None),
            "paths": dict(getattr(status.payload, "paths", {}) or {}),
        }

    def check_status(self) -> None:
        """Verify the orchestration layer is ready (blocking; startup only)."""

        self._request_blocking(
            self._build_event(EventType.STATUS_CHECK, Empty()),
            stop_when=lambda event: event.type is EventType.BACKEND_STATUS,
        )

    def create_session(self) -> str:
        """Create one session and remember its id (blocking; startup only).

        If no explicit key was configured, a key stored in the OS credential vault
        is adopted so it seeds the orchestrator automatically.
        """

        if self._config.api_key is None:
            stored_key = self.load_stored_api_key()
            if stored_key:
                self._config.api_key = stored_key

        events = self._request_blocking(
            self._build_event(
                EventType.SESSION_CREATE,
                SessionCreate(
                    title=self._config.session_title,
                    session_config=self._config.build_session_config(),
                ),
            ),
            stop_when=lambda event: event.type in {EventType.SESSION_STATUS, EventType.ERROR},
        )
        accepted = self._find(events, EventType.ACCEPTED)
        session_id = accepted.session_id
        if not isinstance(session_id, str) or not session_id:
            raise InterfaceError("Orchestrator did not return a session_id for session creation.")
        self._session_id = session_id
        return session_id

    def send_message(self, content: str) -> str:
        """Send one chat message without blocking; return its request id."""

        if not self._session_id:
            raise InterfaceError("No active session exists.")

        event = self._build_event(
            EventType.RUN_MESSAGE,
            RunMessage(content=content),
            session_id=self._session_id,
        )
        request_id = str(event.request_id)
        # Mark the turn in flight *before* it is enqueued, so a turn is "active"
        # from the instant it is sent — closing the race where a shutdown could
        # fire before the orchestrator has even registered the run.
        with self._inflight_lock:
            self._inflight.add(request_id)
        self._bus.put_input(event)
        return request_id

    def interrupt_run(self) -> None:
        """Ask the orchestrator to interrupt the active run (emergency plane)."""

        if not self._session_id:
            return
        self._bus.put_emergency(
            self._build_event(EventType.RUN_STOP, Empty(), session_id=self._session_id)
        )

    def stop_session(self) -> None:
        """Stop the current session (non-blocking)."""

        if not self._session_id:
            return
        self._bus.put_input(
            self._build_event(EventType.SESSION_STOP, Empty(), session_id=self._session_id)
        )

    def set_secret(
        self,
        value: str,
        secret_name: str | None = None,
        persist: bool = True,
    ) -> dict[str, Any]:
        """Store (or clear, when empty) the model API key.

        The vault write is synchronous and local; the orchestrator seeding is sent
        as a fire-and-forget request whose `signal.secret.status` renders through the
        output plane. The returned status reflects the local vault outcome.
        """

        name = secret_name or self._config.credential_name
        normalized = value.strip()

        persisted = False
        if persist:
            persisted = self._persist_secret(name, normalized)

        self._config.api_key = normalized or None

        self._bus.put_input(
            self._build_event(
                EventType.SECRET_SET, SecretSet(value=value, secret_name=name)
            )
        )

        return {
            "secret_name": name,
            "is_set": bool(normalized),
            "persisted": persisted,
            "store": self._secret_store.label,
        }

    def refresh_secret_status(self, secret_name: str | None = None) -> dict[str, Any]:
        """Ask the orchestrator for key status (blocking; startup only)."""

        name = secret_name or self._config.credential_name
        events = self._request_blocking(
            self._build_event(
                EventType.SECRET_STATUS_REQUEST, SecretStatusRequest(secret_name=name)
            ),
            stop_when=lambda event: event.type in {EventType.SECRET_STATUS, EventType.ERROR},
        )
        return self._secret_status(events)

    def load_stored_api_key(self) -> str | None:
        """Return the API key saved in the OS credential vault, if any."""

        try:
            return self._secret_store.get_secret(
                self._config.credential_service,
                self._config.credential_name,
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
                self._secret_store.set_secret(self._config.credential_service, name, normalized_value)
                return True
            self._secret_store.delete_secret(self._config.credential_service, name)
            return False
        except SecretStoreError:
            return False

    def reinitialize_workspace(self) -> dict[str, Any]:
        """Recreate the `.aiix` workspace, resetting config.json to the initial one."""

        return self._config.ensure_workspace(force=True)

    # -- Run state --------------------------------------------------------------

    def has_active_work(self) -> bool:
        """Return whether a chat turn is still awaiting its terminal reply."""

        with self._inflight_lock:
            return bool(self._inflight)

    def note_output(self, event: Event) -> None:
        """Clear a chat turn's in-flight state when its terminal event is rendered.

        The frontend's single output consumer (the printer) calls this for each
        contract event, so run-completion tracking stays consistent with what the
        user actually sees, without the client also draining the output plane.
        """

        if not isinstance(event.request_id, str):
            return
        if event.type in _CHAT_TERMINALS:
            with self._inflight_lock:
                self._inflight.discard(event.request_id)

    def drain(self, timeout: float | None = None) -> bool:
        """Wait until the active chat turn finishes so batch runs complete."""

        limit = self._config.drain_timeout if timeout is None else timeout
        deadline = time.monotonic() + limit
        while time.monotonic() < deadline:
            if not self.has_active_work():
                return True
            time.sleep(0.05)
        return not self.has_active_work()

    # -- Input handling ---------------------------------------------------------

    def handle_input(self, text: str) -> InterfaceResponse:
        """Classify one line of input, act on it, and emit the structured result.

        Classification by leading symbol:
        - no prefix -> a conversation message sent to the orchestration layer
        - `/`       -> an internal command (executed, or `UNKNOWN_COMMAND`)
        - `!`       -> a terminal command run in the local shell
        - `//`/`!!` -> an escape: a literal message starting with `/` or `!`

        The result is pushed onto the IO output plane (so the frontend's single
        renderer draws it) and also returned.
        """

        response = self._classify_and_dispatch(text)
        self._bus.emit_response(response.to_dict())
        return response

    def _classify_and_dispatch(self, text: str) -> InterfaceResponse:
        """Classify one input line and dispatch it to the right handler."""

        stripped = text.strip()
        if not stripped:
            return error_response(text, "Empty input.", code="EMPTY_INPUT")

        if self._awaiting_model_selection and not stripped.startswith(("/", "!")):
            try:
                selected = self.select_model(stripped)
            except InterfaceError as exc:
                return error_response(text, str(exc), code="INVALID_MODEL_SELECTION")
            return command_response(
                text,
                f"Model selected: {selected['model']}",
                data=selected,
            )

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
        """Send one message to the orchestration layer and acknowledge it."""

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

    # -- Request internals ------------------------------------------------------

    def _build_event(
        self,
        event_type: EventType,
        payload: Payload,
        session_id: str | None = None,
    ) -> Event:
        """Build one inbound contract event with a fresh request id.

        The `source` signature marks the frontend as the producer, as the gateway
        contract requires on inbound events.
        """

        return Event(
            type=event_type,
            source=Source.FRONTEND,
            payload=payload,
            request_id=new_message_id("req"),
            session_id=session_id,
        )

    def _request_blocking(
        self,
        request: Event,
        stop_when: Callable[[Event], bool],
        timeout: float | None = None,
    ) -> list[Event]:
        """Send one request and drain the output plane until its reply arrives.

        Startup-only: this consumes the output plane directly, so it must not run
        while the frontend's printer is also draining it.
        """

        self._bus.emit_request_trace(request)
        self._bus.submit(request)

        wait_timeout = self._config.request_timeout if timeout is None else timeout
        deadline = time.monotonic() + wait_timeout
        replies: list[Event] = []
        while time.monotonic() < deadline:
            item = self._bus.poll_output(timeout=deadline - time.monotonic())
            if item is None:
                continue
            if not isinstance(item, Event):
                # Startup is quiet; ignore frontend-local chrome (e.g. the trace of
                # the request we just emitted).
                continue
            if item.request_id != request.request_id:
                continue
            replies.append(item)
            if item.type is EventType.ERROR:
                raise InterfaceError(
                    str(getattr(item.payload, "message", "Unknown orchestrator error."))
                )
            if stop_when(item):
                return replies
        raise InterfaceError(f"Timed out waiting for a reply to {request.type.value}.")

    @staticmethod
    def _secret_status(events: list[Event]) -> dict[str, Any]:
        """Extract secret status fields from a signal.secret.status event."""

        event = GatewayClient._find(events, EventType.SECRET_STATUS)
        payload = event.payload
        return {
            "secret_name": getattr(payload, "secret_name", None),
            "is_set": bool(getattr(payload, "is_set", False)),
            "masked": getattr(payload, "masked", None),
        }

    @staticmethod
    def _find(events: list[Event], event_type: EventType) -> Event:
        """Return the first event of the requested type or raise a clear error."""

        for event in events:
            if event.type is event_type:
                return event
        raise InterfaceError(f"Did not receive expected event: {event_type.value}")
