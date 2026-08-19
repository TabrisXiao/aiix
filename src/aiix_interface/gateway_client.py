"""The frontend-side client for the orchestration layer's gateway conduit.

`GatewayClient` turns protocol actions into typed backend contract events. There
is no subprocess transport: the frontend and orchestrator share one in-process
`EventBus`. User-language parsing, `/commands`, and `!terminal` execution belong
to `aiix_interface.protocol.InterfaceProtocol`; rendering remains a frontend
concern.

Two request styles:

- **Non-blocking** (`send_message`, `interrupt_run`, `stop_session`, `set_secret`):
  the request is enqueued and the reply renders later as an event on the output
  plane. This is the normal interactive path.
- **Blocking** (`check_status`, `create_session`, `refresh_secret_status`): the
  client puts the request and then drains the output plane itself until the
  matching reply arrives. These are used only during **startup**, before the
  frontend's output-draining printer is running — never concurrently with it.

A plain protocol message becomes a `request.run.message`; interface and terminal
commands never touch the agent runtime.
"""

from __future__ import annotations

import threading
import time
from pathlib import Path
from typing import Any, Callable

from aiix.domain.protocol import new_message_id
from aiix.orchestration.event_contract import (
    Empty,
    Event,
    EventType,
    Payload,
    RunMessage,
    RuntimeCancelRequest,
    RuntimeInstructionRequest,
    RuntimeStatusRequest,
    RuntimeSubscribeRequest,
    SecretSet,
    SecretStatusRequest,
    ToolConfirm,
    InterfaceAttach,
    SessionCreate,
    SessionConfigUpdate,
    SessionResume,
    Source,
    WorkspaceInit,
)

from aiix.orchestration.event_bus import EventBus
from aiix.orchestration.ports import ORCHESTRATOR_TARGET

from aiix_interface.config import InterfaceConfig
from aiix_interface.secrets import (
    InMemorySecretStore,
    SecretStore,
    SecretStoreError,
    resolve_secret_store,
)



class InterfaceError(RuntimeError):
    """Raised when the client cannot complete a gateway operation."""


class GatewayClient:
    """Turn frontend intent into gateway contract requests over a shared IO."""

    def __init__(
        self,
        config: InterfaceConfig,
        bus: EventBus,
        secret_store: SecretStore | None = None,
        core_tool_service: Any | None = None,
    ) -> None:
        """Store configuration, the shared event bus, and the secret vault."""

        self._config = config
        self._bus = bus
        self._core_tool_service = core_tool_service
        self._inflight: set[str] = set()
        self._inflight_lock = threading.Lock()
        if secret_store is not None:
            self._secret_store: SecretStore = secret_store
        elif config.use_credential_store:
            self._secret_store = resolve_secret_store()
        else:
            self._secret_store = InMemorySecretStore()
        self._session_id: str | None = None
        # The port identity the orchestrator assigns at `attach()`. Empty until then,
        # which is the pre-handshake path where outbound traffic uses the plane.
        self._interface_id: str = ""
        # A port back to the orchestrator, taken once attached. None means "submit
        # directly" — either not attached yet, or no orchestrator to hold a port to.
        self._orchestrator_port: Any | None = None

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

    def available_secret_names(self) -> list[str]:
        """Return configured credential names in display order."""

        return list(self._config.secrets)

    def select_model(self, selector: str) -> dict[str, Any]:
        """Resolve, persist, and apply a model to the active session."""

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
        try:
            self._config.persist_selected_model(model)
        except (OSError, ValueError) as exc:
            raise InterfaceError(f"Could not save model selection: {exc}") from exc
        self._config.current_model = model
        self._config.credential_name = backend["credential_name"]
        self._config.session_config["model"] = model
        stored_key = self.load_stored_api_key()
        available_key = stored_key or self._config.load_environment_api_key(
            backend["credential_name"]
        )
        self._config.api_key = available_key
        self._bus.put_input(
            self._build_event(
                EventType.SESSION_CONFIG_UPDATE,
                SessionConfigUpdate(session_config={"model": model}),
                session_id=self._session_id,
            )
        )
        if available_key:
            self._bus.put_input(
                self._build_event(
                    EventType.SECRET_SET,
                    SecretSet(value=available_key, secret_name=backend["credential_name"]),
                )
            )
        return {
            "model": model,
            "adapter_type": backend["adapter_type"],
            "credential_name": backend["credential_name"],
        }

    # -- Actions ----------------------------------------------------------------

    def list_tool_calls(self) -> dict[str, object]:
        """Return every implemented tool exposed for direct core invocation."""

        if not self._session_id:
            raise InterfaceError("No active session exists.")
        if self._core_tool_service is None:
            raise InterfaceError("Direct core tool calls are unavailable.")
        try:
            description = self._core_tool_service.list_core_tool_definitions(
                self._session_id
            )
        except Exception as exc:  # noqa: BLE001
            raise InterfaceError(f"Could not list agent tools: {exc}") from exc
        return dict(description)

    def call_tool(
        self,
        tool_name: str,
        arguments: dict[str, object],
    ) -> dict[str, object]:
        """Execute one direct core tool call without creating an agent turn."""

        if not self._session_id:
            raise InterfaceError("No active session exists.")
        if self.has_active_work():
            raise InterfaceError(
                "Cannot call a core tool while an agent run is active."
            )
        if self._core_tool_service is None:
            raise InterfaceError("Direct core tool calls are unavailable.")
        try:
            result = self._core_tool_service.execute_direct_tool_call(
                self._session_id,
                tool_name,
                dict(arguments),
            )
        except KeyError as exc:
            raise InterfaceError(f"Unknown agent tool: {tool_name}") from exc
        except Exception as exc:  # noqa: BLE001
            raise InterfaceError(f"Could not execute agent tool: {exc}") from exc
        return dict(result)

    @property
    def interface_id(self) -> str:
        """Return the port identity the orchestrator assigned, or "" before attaching."""

        return self._interface_id

    def attach(self) -> str:
        """Ask the orchestrator for a port of this frontend's own (blocking).

        The first startup step, before `init_workspace`: a frontend needs somewhere to
        receive replies before it can meaningfully ask for anything else, which is why
        the orchestrator answers this without a workspace.

        The request carries no identity. One this frontend chose would be one it could
        forge, so the orchestrator assigns it — exactly as it does for a runtime.

        Attaching is not required. A frontend that skips it still works: the
        orchestrator has nobody to address and writes to the output plane instead. That
        is what keeps older frontends running while this moves over.
        """

        events = self._request_blocking(
            self._build_event(EventType.INTERFACE_ATTACH, InterfaceAttach()),
            stop_when=lambda event: event.type
            in {EventType.INTERFACE_ATTACHED, EventType.ERROR},
        )
        attached = self._find(events, EventType.INTERFACE_ATTACHED)
        self._interface_id = str(getattr(attached.payload, "interface_id", "") or "")
        # Having been given an identity, take a port back to the orchestrator and use
        # it from here on. Sends are then addressed and observable as port traffic,
        # rather than appearing on a plane with no stated sender.
        io = getattr(self._core_tool_service, "io", None)
        if io is not None and self._interface_id:
            self._orchestrator_port = io.get_port(
                ORCHESTRATOR_TARGET,
                self._interface_id,
            )
        return self._interface_id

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

    def create_session(self, workspace: str | None = None) -> str:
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
                    workspace=workspace or str(Path.cwd().resolve()),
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

    def list_sessions(self) -> list[dict[str, Any]]:
        """Return durable session summaries ordered from newest to oldest."""

        events = self._request_blocking(
            self._build_event(EventType.SESSION_LIST, Empty()),
            stop_when=lambda event: event.type in {EventType.SESSION_CATALOG, EventType.ERROR},
        )
        catalog = self._find(events, EventType.SESSION_CATALOG)
        sessions = getattr(catalog.payload, "sessions", ())
        return [dict(session) for session in sessions if isinstance(session, dict)]

    def resume_session(self, session_id: str) -> dict[str, Any]:
        """Resume one durable session and adopt its model and visible history."""

        normalized = session_id.strip()
        if not normalized:
            raise InterfaceError("A session_id is required to resume a session.")
        events = self._request_blocking(
            self._build_event(
                EventType.SESSION_RESUME,
                SessionResume(session_id=normalized),
                session_id=normalized,
            ),
            stop_when=lambda event: event.type in {EventType.SESSION_RESUMED, EventType.ERROR},
        )
        resumed = self._find(events, EventType.SESSION_RESUMED)
        if not resumed.session_id:
            raise InterfaceError("Orchestrator did not identify the resumed session.")

        payload = resumed.payload
        session_config = dict(getattr(payload, "session_config", {}) or {})
        model = session_config.get("model")
        if isinstance(model, str) and model in self._config.models:
            backend = self._config.models[model]
            self._config.current_model = model
            self._config.credential_name = backend["credential_name"]
            self._config.session_config["model"] = model
            available_key = self.load_stored_api_key() or self._config.load_environment_api_key(
                backend["credential_name"]
            )
            self._config.api_key = available_key
            if available_key:
                self._bus.put_input(
                    self._build_event(
                        EventType.SECRET_SET,
                        SecretSet(
                            value=available_key,
                            secret_name=backend["credential_name"],
                        ),
                    )
                )

        self._session_id = resumed.session_id
        raw_agents = getattr(payload, "agents", {})
        messages = getattr(payload, "messages", ())
        command_tool_calls = getattr(payload, "command_tool_calls", ())
        return {
            "session_id": resumed.session_id,
            "title": str(getattr(payload, "title", "") or ""),
            "status": str(getattr(payload, "status", "") or ""),
            "updated_at": str(getattr(payload, "updated_at", "") or ""),
            "main_runtime_id": str(getattr(payload, "main_runtime_id", "") or ""),
            "agents": {
                str(runtime_id): dict(agent)
                for runtime_id, agent in (
                    raw_agents.items() if isinstance(raw_agents, dict) else ()
                )
                if isinstance(agent, dict)
            },
            "session_config": session_config,
            "session_metadata": dict(getattr(payload, "session_metadata", {}) or {}),
            "command_tool_calls": [
                dict(record)
                for record in command_tool_calls
                if isinstance(record, dict)
            ],
            "messages": [
                dict(message) for message in messages if isinstance(message, dict)
            ],
        }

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

    def confirm_tool(
        self,
        signature: str,
        decision: str,
        message: str | None = None,
    ) -> str:
        """Resolve one backend tool-confirmation request without blocking."""

        if not self._session_id:
            raise InterfaceError("No active session exists.")
        event = self._build_event(
            EventType.TOOL_CONFIRM,
            ToolConfirm(signature=signature, decision=decision, message=message),
            session_id=self._session_id,
        )
        self._bus.put_input(event)
        return str(event.request_id)

    def list_runtimes(self) -> str:
        """Request the active session's durable/live runtime catalog."""

        return self._submit_runtime_request(EventType.RUNTIME_LIST, Empty())

    def runtime_status(self, runtime_id: str) -> str:
        """Request one runtime's immediate or durable lifecycle state."""

        return self._submit_runtime_request(
            EventType.RUNTIME_STATUS_REQUEST,
            RuntimeStatusRequest(runtime_id=runtime_id),
        )

    def cancel_runtime(
        self,
        runtime_id: str,
        *,
        reason: str = "frontend requested runtime cancellation",
        terminate: bool = False,
    ) -> str:
        """Cancel runtime work through the emergency input plane."""

        return self._submit_runtime_request(
            EventType.RUNTIME_CANCEL,
            RuntimeCancelRequest(
                runtime_id=runtime_id,
                reason=reason,
                terminate=terminate,
            ),
        )

    def instruct_runtime(self, runtime_id: str, content: str) -> str:
        """Send a safe-checkpoint instruction to an active runtime."""

        return self._submit_runtime_request(
            EventType.RUNTIME_INSTRUCTION,
            RuntimeInstructionRequest(runtime_id=runtime_id, content=content),
        )

    def subscribe_runtime(
        self,
        runtime_id: str | None,
        *,
        enabled: bool,
    ) -> str:
        """Enable or disable lifecycle projections for one runtime or all."""

        return self._submit_runtime_request(
            EventType.RUNTIME_SUBSCRIBE,
            RuntimeSubscribeRequest(runtime_id=runtime_id, enabled=enabled),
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

        if name == self._config.credential_name:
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

    def load_stored_secret(self, secret_name: str | None = None) -> str | None:
        """Return one credential saved in the OS vault, if any."""

        name = secret_name or self._config.credential_name
        try:
            return self._secret_store.get_secret(
                self._config.credential_service,
                name,
            )
        except SecretStoreError:
            return None

    def load_stored_api_key(self) -> str | None:
        """Return the selected model's API key from the OS vault, if any."""

        return self.load_stored_secret()

    def has_secret(self, secret_name: str) -> bool:
        """Return whether a configured credential currently has a value."""

        name = secret_name.strip()
        if not name:
            return False
        if self.load_stored_secret(name):
            return True
        if name == self._config.credential_name and self._config.api_key:
            return True
        return bool(self._config.load_environment_api_key(name))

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
        # The event says whether it closed its request. Asking it beats keeping a list
        # of which types happen to be terminal — such a list is wrong the moment a
        # type is added, and silently so: the request just never clears.
        instruction_terminal = (
            event.type is EventType.AGENT_INSTRUCTION
            and getattr(event.payload, "status", None) in {"applied", "rejected"}
        )
        if event.final or instruction_terminal:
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

    # -- Request internals ------------------------------------------------------

    def _submit_runtime_request(self, event_type: EventType, payload: Payload) -> str:
        """Submit one correlated, non-blocking runtime frontend request."""

        if not self._session_id:
            raise InterfaceError("No active session exists.")
        event = self._build_event(event_type, payload, session_id=self._session_id)
        self._send(event)
        return str(event.request_id)

    def _send(self, event: Event) -> None:
        """Send one request to the orchestrator.

        Through this frontend's port once it has attached, so inbound traffic is
        *addressed* rather than written to a shared plane. The plane still carries the
        bytes underneath; what has moved is who the frontend is talking to.

        Before attaching — or in a composition with no orchestrator to hold a port to —
        it submits directly, which is the path a frontend that never handshakes takes.
        """

        port = self._orchestrator_port
        if port is None:
            self._bus.submit(event)
            return
        outcome = port.send({"name": "event", "data": {"event": event}})
        if outcome != "accepted":
            raise InterfaceError(f"The orchestrator did not accept the request: {outcome}")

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
        self._send(request)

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
