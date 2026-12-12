"""The frontend-side client for the orchestration layer's gateway conduit.

`GatewayClient` turns protocol actions into typed backend contract events. There
is no subprocess transport: the frontend and orchestrator share one in-process
`EventBus`. User-language parsing, `/commands`, and `!terminal` execution belong
to `aiix_interface.protocol.InterfaceProtocol`; rendering remains a frontend
concern.

Two request styles:

- **Non-blocking** (`send_message`, `interrupt_run`, `stop_session`, `set_secret`):
  the request is sent and the reply renders later, when the frontend's consumer
  reads it off this client's inbox. This is the normal interactive path.
- **Blocking** (`init_workspace`, `create_session`, `refresh_secret_status`): the
  client sends the request and then drains its own inbox until the matching reply
  arrives. These are used only during **startup**, before the frontend's renderer
  is draining that inbox — never concurrently with it.

The inbox is this client's own, not a shared plane: it is the far end of the port
the orchestrator was handed at `attach()`.

**Every request leaves through `_send`**, which addresses the orchestrator by port once
attached. There is no second inbound route: a request that went straight to the bus
would carry no sender, and would be invisible to the port tap developer mode records
through. The one exception is the unattached case, where `_send` submits directly
because there is no port to hold — a composition with no orchestrator to attach to.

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
    Payload,
    RunMessage,
    RuntimeCancelRequest,
    RuntimeInstructionRequest,
    RuntimeStatusRequest,
    RuntimeSubscribeRequest,
    SecretSet,
    SecretStatusRequest,
    ToolConfirm,
    TempCleanupRequest,
    SessionCreate,
    SessionConfigUpdate,
    SessionResume,
    ShellJobRecovery,
    Source,
    WorkspaceInit,
    build_workflow_package,
)

from aiix.orchestration.event_bus import EventBus
from aiix.orchestration.ports import (
    ORCHESTRATOR_TARGET,
    InterfaceEndpoint,
    OrchestratorEndpoint,
    PortPackage,
)

from aiix_interface.config import InterfaceConfig
from aiix_interface.cost_report import ADMIN_COST_SECRET_NAMES
from aiix_interface.inbox import InterfaceInbox
from aiix_interface.secrets import (
    InMemorySecretStore,
    SecretStore,
    SecretStoreError,
    resolve_secret_store,
)



class InterfaceError(RuntimeError):
    """Raised when the client cannot complete a gateway operation."""


InboundDataType = OrchestratorEndpoint.PortDataType
FrontendDataType = InterfaceEndpoint.PortDataType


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
        self._awaiting_delegation = False
        self._inflight_lock = threading.Lock()
        if secret_store is not None:
            self._secret_store: SecretStore = secret_store
        elif config.use_credential_store:
            self._secret_store = resolve_secret_store()
        else:
            self._secret_store = InMemorySecretStore()
        self._session_id: str | None = None
        # The engine that runs the active session's turns, as the backend reported
        # it when the session was created or resumed. Empty before then.
        self._session_engine = ""
        # The main agent's latest backend conversation status (usage, cost, and
        # realized context), as the last session update or resume reported it.
        self._conversation_status: dict[str, Any] = {}
        # Where replies land. It exists before `attach()` because attaching is how
        # the orchestrator is *given* it: a frontend has to be able to receive before
        # it can be told the identity it will be addressed by.
        self._inbox = InterfaceInbox()
        # Unfinished jobs an earlier AIIX run left, as workspace init reported them,
        # until the user answers the recovery question.
        self._pending_job_recovery = 0
        # The port identity the orchestrator assigns at `attach()`. Empty until then.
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
    def inbox(self) -> InterfaceInbox:
        """Return this frontend's own receive queue, which its renderer drains."""

        return self._inbox

    @property
    def config(self) -> InterfaceConfig:
        """Return the configuration this client was built with."""

        return self._config

    @property
    def session_id(self) -> str | None:
        """Return the active session id, once one is created."""

        return self._session_id

    @property
    def session_engine(self) -> str:
        """Return the active session's engine name, once a session is open."""

        return self._session_engine

    @property
    def current_model(self) -> str:
        """Return the model selected for this frontend session."""

        return self._config.current_model

    @property
    def conversation_status(self) -> dict[str, Any]:
        """Return the main agent's latest conversation status (a copy)."""

        return dict(self._conversation_status)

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
        self._send(
            self._build_package(
                InboundDataType.SESSION_CONFIG_UPDATE,
                SessionConfigUpdate(session_config={"model": model}),
                session_id=self._session_id,
            )
        )
        if available_key:
            self._send(
                self._build_package(
                    InboundDataType.SECRET_SET,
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
        """Hand the orchestrator this frontend's inbox and take back its identity.

        The first startup step, before `init_workspace`, and the one exchange that is
        not a request: creating a conduit cannot travel over the conduit it creates.
        A frontend needs somewhere to receive replies before it can meaningfully ask
        for anything, so it gives the orchestrator `inbox.deliver` — where to reach it
        — and is given back the id it will be addressed by from now on.

        The frontend still names nothing. An identity it chose would be one it could
        forge, so the orchestrator assigns it, exactly as it does for a runtime. The
        `info.interface.attached` announcement follows through the new port, and
        reading it here is what proves that port delivers before startup goes on.

        Attaching is required. Without a port the orchestrator has nobody to address
        and every reply is dropped.
        """

        attach = getattr(self._core_tool_service, "attach_interface", None)
        if attach is None:
            raise InterfaceError("This composition has no orchestrator to attach to.")
        interface_id = str(attach(self._inbox.deliver) or "")
        if not interface_id:
            raise InterfaceError("The orchestrator did not assign an interface id.")

        announced = self._await_attached(interface_id)
        self._interface_id = announced
        # Having been given an identity, take a port back to the orchestrator and use
        # it from here on, so sends are addressed and carry a stated sender.
        io = getattr(self._core_tool_service, "io", None)
        if io is not None:
            self._orchestrator_port = io.get_port(
                ORCHESTRATOR_TARGET,
                self._interface_id,
            )
        return self._interface_id

    def _await_attached(self, interface_id: str) -> str:
        """Read the attach announcement off the new port and confirm it matches.

        Delivery is synchronous, so the announcement is normally already queued. The
        wait exists so a port that does not deliver fails loudly here rather than as a
        silent absence of output later.
        """

        deadline = time.monotonic() + self._config.request_timeout
        while time.monotonic() < deadline:
            item = self._inbox.poll(timeout=deadline - time.monotonic())
            if not isinstance(item, PortPackage):
                continue
            if item.data_type is not FrontendDataType.INTERFACE_ATTACHED:
                continue
            announced = str(getattr(item.payload, "interface_id", "") or "")
            if announced != interface_id:
                raise InterfaceError(
                    "The orchestrator announced a different interface id "
                    f"({announced!r}) than it assigned ({interface_id!r})."
                )
            return announced
        raise InterfaceError("The assigned interface port never delivered its id.")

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
            self._build_package(
                InboundDataType.WORKSPACE_INIT,
                WorkspaceInit(path=workspace_path),
            ),
            stop_when=lambda package: package.data_type
            in {FrontendDataType.WORKSPACE_STATUS, FrontendDataType.ERROR},
        )
        status = self._find(events, FrontendDataType.WORKSPACE_STATUS)
        self._pending_job_recovery = int(
            getattr(status.payload, "pending_job_recovery", 0) or 0
        )
        # `config.json` was prepared up front by `ensure_workspace` before the backend
        # started, so there is nothing to write here — the backend has just loaded it.
        return {
            "status": getattr(status.payload, "status", None),
            "root": getattr(status.payload, "root", None),
            "paths": dict(getattr(status.payload, "paths", {}) or {}),
            "pending_job_recovery": self._pending_job_recovery,
        }

    @property
    def pending_job_recovery(self) -> int:
        """Return how many unfinished earlier jobs still wait for the user's answer."""

        return self._pending_job_recovery

    def recover_shell_jobs(self, decision: str) -> str:
        """Send the user's answer about earlier unfinished jobs (non-blocking).

        `recover` reattaches or settles them; `discard` stops and deletes them. The
        result renders from `signal.shell_jobs.recovery`.
        """

        if decision not in {"recover", "discard"}:
            raise InterfaceError("Shell job recovery decision must be recover or discard.")
        self._pending_job_recovery = 0
        return self._submit_runtime_request(
            InboundDataType.SHELL_JOBS_RECOVER,
            ShellJobRecovery(decision=decision),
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
            self._build_package(
                InboundDataType.SESSION_CREATE,
                SessionCreate(
                    title=self._config.session_title,
                    session_config=self._config.build_session_config(),
                    workspace=workspace or str(Path.cwd().resolve()),
                ),
            ),
            stop_when=lambda package: package.data_type
            in {FrontendDataType.SESSION_STATUS, FrontendDataType.ERROR},
        )
        accepted = self._find(events, FrontendDataType.ACCEPTED)
        session_id = accepted.session_id
        if not isinstance(session_id, str) or not session_id:
            raise InterfaceError("Orchestrator did not return a session_id for session creation.")
        self._session_id = session_id
        self._awaiting_delegation = False
        created = next(
            (
                package
                for package in events
                if package.data_type is FrontendDataType.SESSION_STATUS
            ),
            None,
        )
        self._session_engine = str(
            getattr(getattr(created, "payload", None), "engine", "") or ""
        )
        # Non-blocking: the single frontend consumer will render a warning when the
        # configured limit is reached, and cleanup remains an explicit confirmation.
        self.temp_status()
        return session_id

    def list_sessions(self) -> list[dict[str, Any]]:
        """Return durable session summaries ordered from newest to oldest."""

        events = self._request_blocking(
            self._build_package(InboundDataType.SESSION_LIST, Empty()),
            stop_when=lambda package: package.data_type
            in {FrontendDataType.SESSION_CATALOG, FrontendDataType.ERROR},
        )
        catalog = self._find(events, FrontendDataType.SESSION_CATALOG)
        sessions = getattr(catalog.payload, "sessions", ())
        return [dict(session) for session in sessions if isinstance(session, dict)]

    def resume_session(self, session_id: str) -> dict[str, Any]:
        """Resume one durable session and adopt its model and visible history."""

        normalized = session_id.strip()
        if not normalized:
            raise InterfaceError("A session_id is required to resume a session.")
        events = self._request_blocking(
            self._build_package(
                InboundDataType.SESSION_RESUME,
                SessionResume(session_id=normalized),
                session_id=normalized,
            ),
            stop_when=lambda package: package.data_type
            in {FrontendDataType.SESSION_RESUMED, FrontendDataType.ERROR},
        )
        resumed = self._find(events, FrontendDataType.SESSION_RESUMED)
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
                self._send(
                    self._build_package(
                        InboundDataType.SECRET_SET,
                        SecretSet(
                            value=available_key,
                            secret_name=backend["credential_name"],
                        ),
                    )
                )

        self._session_id = resumed.session_id
        self._awaiting_delegation = False
        self._session_engine = str(getattr(payload, "engine", "") or "")
        self._remember_conversation_status(getattr(payload, "session_metadata", None))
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
            "engine": self._session_engine,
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
        """Send one chat message without blocking; return its lifecycle signature."""

        if not self._session_id:
            raise InterfaceError("No active session exists.")

        package = self._build_package(
            InboundDataType.RUN_MESSAGE,
            RunMessage(content=content),
            session_id=self._session_id,
        )
        signature = str(package.signature)
        # Mark the turn in flight *before* it is enqueued, so a turn is "active"
        # from the instant it is sent — closing the race where a shutdown could
        # fire before the orchestrator has even registered the run.
        with self._inflight_lock:
            self._inflight.add(signature)
        self._send(package)
        return signature

    def compact_context(self) -> str:
        """Ask for a manual context compaction; return its lifecycle signature."""

        if not self._session_id:
            raise InterfaceError("No active session exists.")
        package = self._build_package(
            InboundDataType.RUN_COMPACT,
            Empty(),
            session_id=self._session_id,
        )
        signature = str(package.signature)
        with self._inflight_lock:
            self._inflight.add(signature)
        self._send(package)
        return signature

    def interrupt_run(self) -> None:
        """Ask the orchestrator to interrupt the active run.

        Sent through the port like every other request. It still preempts queued input:
        `EventBus.submit` routes by `package.data_type.is_emergency`, so priority is a
        property of the receiver-owned data type, not of which method enqueued it.
        """

        if not self._session_id:
            return
        self._send(
            self._build_package(
                InboundDataType.RUN_STOP,
                Empty(),
                session_id=self._session_id,
            )
        )

    def confirm_tool(
        self,
        signature: str,
        decision: str,
        rejection_reason: str | None = None,
    ) -> str:
        """Resolve a tool request, optionally carrying a separate reject reason."""

        if not self._session_id:
            raise InterfaceError("No active session exists.")
        package = self._build_package(
            InboundDataType.TOOL_CONFIRM,
            ToolConfirm(
                signature=signature,
                decision=decision,
                rejection_reason=rejection_reason,
            ),
            session_id=self._session_id,
        )
        self._send(package)
        return str(package.signature)

    def list_runtimes(self) -> str:
        """Request the active session's durable/live runtime catalog."""

        return self._submit_runtime_request(InboundDataType.RUNTIME_LIST, Empty())

    def orchestrator_status(self) -> str:
        """Request the orchestrator status summary without blocking the renderer.

        Needs no session: the summary covers every runtime and module the
        orchestrator manages, including the shared ones no session owns.
        """

        package = self._build_package(
            InboundDataType.ORCHESTRATOR_STATUS_REQUEST,
            Empty(),
            session_id=self._session_id,
        )
        self._send(package)
        return str(package.signature)

    def temp_status(self) -> str:
        """Request workspace temp usage without blocking the renderer."""

        return self._submit_runtime_request(
            InboundDataType.TEMP_STATUS_REQUEST,
            Empty(),
        )

    def cost_today(self) -> str:
        """Request today's organization spend without blocking the renderer.

        Admin keys saved in the OS vault are seeded first: they are not the model's
        key, so startup never sent them. Both packages take the ordinary FIFO plane,
        so the backend holds the keys before it runs the query.
        """

        for name in ADMIN_COST_SECRET_NAMES:
            value = self.load_stored_secret(name)
            if value:
                self._send(
                    self._build_package(
                        InboundDataType.SECRET_SET,
                        SecretSet(value=value, secret_name=name),
                    )
                )
        package = self._build_package(
            InboundDataType.COST_TODAY,
            Empty(),
            session_id=self._session_id,
        )
        self._send(package)
        return str(package.signature)

    def terminate_orchestrator(self) -> str:
        """Ask the in-process orchestrator to terminate every runtime and stop."""

        package = self._build_package(
            InboundDataType.ORCHESTRATOR_TERMINATE,
            Empty(),
            session_id=self._session_id,
        )
        self._send(package)
        return str(package.signature)

    def cleanup_temp(self) -> str:
        """Request confirmed deletion of eligible inactive temp artifacts."""

        return self._submit_runtime_request(
            InboundDataType.TEMP_CLEANUP,
            TempCleanupRequest(confirmed=True),
        )

    def runtime_status(self, runtime_id: str) -> str:
        """Request one runtime's immediate or durable lifecycle state."""

        return self._submit_runtime_request(
            InboundDataType.RUNTIME_STATUS_REQUEST,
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
            InboundDataType.RUNTIME_CANCEL,
            RuntimeCancelRequest(
                runtime_id=runtime_id,
                reason=reason,
                terminate=terminate,
            ),
        )

    def instruct_runtime(self, runtime_id: str, content: str) -> str:
        """Send a safe-checkpoint instruction to an active runtime."""

        return self._submit_runtime_request(
            InboundDataType.RUNTIME_INSTRUCTION,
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
            InboundDataType.RUNTIME_SUBSCRIBE,
            RuntimeSubscribeRequest(runtime_id=runtime_id, enabled=enabled),
        )

    def stop_session(self) -> None:
        """Stop the current session (non-blocking)."""

        if not self._session_id:
            return
        self._send(
            self._build_package(
                InboundDataType.SESSION_STOP,
                Empty(),
                session_id=self._session_id,
            )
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
        frontend's inbox. The returned status reflects the local vault outcome.
        """

        name = secret_name or self._config.credential_name
        normalized = value.strip()

        persisted = False
        if persist:
            persisted = self._persist_secret(name, normalized)

        if name == self._config.credential_name:
            self._config.api_key = normalized or None

        self._send(
            self._build_package(
                InboundDataType.SECRET_SET,
                SecretSet(value=value, secret_name=name),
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
            self._build_package(
                InboundDataType.SECRET_STATUS_REQUEST,
                SecretStatusRequest(secret_name=name),
            ),
            stop_when=lambda package: package.data_type
            in {FrontendDataType.SECRET_STATUS, FrontendDataType.ERROR},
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

    def note_output(self, package: PortPackage) -> None:
        """Clear in-flight state when a terminal workflow package is rendered.

        The frontend's single output consumer (the printer) calls this for each
        contract event, so run-completion tracking stays consistent with what the
        user actually sees, without the client also draining the inbox.
        """

        if package.data_type is FrontendDataType.SESSION_UPDATED:
            self._remember_conversation_status(
                getattr(package.payload, "session_metadata", None)
            )
        if not isinstance(package.signature, str):
            return
        # The event says whether it closed its request. Asking it beats keeping a list
        # of which types happen to be terminal — such a list is wrong the moment a
        # type is added, and silently so: the request just never clears.
        instruction_terminal = (
            package.data_type is FrontendDataType.AGENT_INSTRUCTION
            and getattr(package.payload, "status", None) in {"applied", "rejected"}
        )
        if package.final or instruction_terminal:
            with self._inflight_lock:
                if (package.data_type is FrontendDataType.RUN_RESPONSE
                        and package.session_id == self.session_id):
                    # Batch clients must let an operator finish after the main
                    # turn yields. Interactive input stays available meanwhile.
                    self._awaiting_delegation = getattr(package.payload, "mode", "") == "yielded"
                self._inflight.discard(package.signature)

    def _remember_conversation_status(self, metadata: object) -> None:
        """Keep the main agent's conversation status from session metadata."""

        status = metadata.get("conversation_status") if isinstance(metadata, dict) else None
        if isinstance(status, dict):
            self._conversation_status = dict(status)

    def drain(self, timeout: float | None = None) -> bool:
        """Wait until the active chat turn finishes so batch runs complete."""

        limit = self._config.drain_timeout if timeout is None else timeout
        deadline = time.monotonic() + limit
        while time.monotonic() < deadline:
            with self._inflight_lock:
                if not self._inflight and not self._awaiting_delegation:
                    return True
            time.sleep(0.05)
        with self._inflight_lock:
            return not self._inflight and not self._awaiting_delegation

    # -- Request internals ------------------------------------------------------

    def _submit_runtime_request(
        self,
        data_type: OrchestratorEndpoint.PortDataType,
        payload: Payload,
    ) -> str:
        """Submit one correlated, non-blocking runtime frontend request."""

        if not self._session_id:
            raise InterfaceError("No active session exists.")
        package = self._build_package(data_type, payload, session_id=self._session_id)
        self._send(package)
        return str(package.signature)

    def _send(self, package: PortPackage) -> None:
        """Send one request to the orchestrator.

        Through this frontend's port once it has attached, so inbound traffic is
        *addressed* rather than written to a shared plane. The plane still carries the
        bytes underneath; what has moved is who the frontend is talking to.

        Before attaching — or in a composition with no orchestrator to hold a port to —
        it submits directly, which is the path a frontend that never handshakes takes.
        """

        port = self._orchestrator_port
        if port is None:
            self._bus.submit(package)
            return
        outcome = port.send(package)
        if outcome != "accepted":
            raise InterfaceError(f"The orchestrator did not accept the request: {outcome}")

    def _build_package(
        self,
        data_type: OrchestratorEndpoint.PortDataType,
        payload: Payload,
        session_id: str | None = None,
    ) -> PortPackage:
        """Build one addressed workflow package with a fresh lifecycle signature.

        The `source` signature marks the frontend as the producer, as the gateway
        contract requires on inbound events.
        """

        return build_workflow_package(
            data_type,
            payload,
            source=Source.FRONTEND,
            signature=new_message_id("sig"),
            session_id=session_id,
        )

    def _request_blocking(
        self,
        request: PortPackage,
        stop_when: Callable[[PortPackage], bool],
        timeout: float | None = None,
    ) -> list[PortPackage]:
        """Send one request and drain this client's inbox until its reply arrives.

        Startup-only: this consumes the inbox directly, so it must not run while the
        frontend's renderer is also draining it.
        """

        self._inbox.note_request(request)
        self._send(request)

        wait_timeout = self._config.request_timeout if timeout is None else timeout
        deadline = time.monotonic() + wait_timeout
        replies: list[PortPackage] = []
        # Packages for other work are set aside, not dropped: a resumed session's
        # waiting job notice can wake a turn during startup, and the renderer that
        # starts afterwards must still see that turn from its first package.
        held: list[PortPackage] = []
        try:
            while time.monotonic() < deadline:
                item = self._inbox.poll(timeout=deadline - time.monotonic())
                if item is None:
                    continue
                if not isinstance(item, PortPackage):
                    # Ignore frontend-local chrome (e.g. the trace of the request
                    # we just noted).
                    continue
                if item.signature != request.signature:
                    held.append(item)
                    continue
                replies.append(item)
                if item.data_type is FrontendDataType.ERROR:
                    raise InterfaceError(
                        str(
                            getattr(
                                item.payload, "message", "Unknown orchestrator error."
                            )
                        )
                    )
                if stop_when(item):
                    return replies
            raise InterfaceError(
                f"Timed out waiting for a reply to {request.data_type.value}."
            )
        finally:
            self._inbox.requeue_front(held)

    @staticmethod
    def _secret_status(packages: list[PortPackage]) -> dict[str, Any]:
        """Extract secret status fields from a signal.secret.status event."""

        package = GatewayClient._find(packages, FrontendDataType.SECRET_STATUS)
        payload = package.payload
        return {
            "secret_name": getattr(payload, "secret_name", None),
            "is_set": bool(getattr(payload, "is_set", False)),
            "masked": getattr(payload, "masked", None),
        }

    @staticmethod
    def _find(
        packages: list[PortPackage],
        data_type: InterfaceEndpoint.PortDataType,
    ) -> PortPackage:
        """Return the first package of the requested type or raise clearly."""

        for package in packages:
            if package.data_type is data_type:
                return package
        raise InterfaceError(f"Did not receive expected package: {data_type.value}")
