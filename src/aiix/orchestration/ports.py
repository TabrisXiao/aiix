"""Ports: the single conduit runtimes use to reach one another.

A runtime never holds a reference to another runtime. It asks the Orchestrator for a
*port* — a pipe to a target — and sends packages through it. Every send therefore
passes through Orchestrator-owned code, which is what makes the traffic observable and
what keeps a model-authored runtime from addressing a target it was not given.

A package is deliberately small:

    {"data_type": Receiver.PortDataType.MEMBER, "data": { }}

`data_type` is a member of the receiving class's public `PortDataType` enum. `data`
is that type's content. Sending is admission only: the return value says whether the
target took the package, never what became of the work. Completion travels as later
packages carrying the same signature.
"""

from __future__ import annotations

from dataclasses import fields as dataclass_fields, is_dataclass
from enum import Enum
from typing import Any, Callable

from aiix.domain.protocol import new_message_id
from aiix.runtime.runtime_object import RuntimeInstruction, RuntimeObject
from aiix.runtime.runtime_scheduler import RuntimeMailboxFullError

# `send` outcomes. The draft contract names accepted/unknown_data; capacity and
# lifecycle refusals need representing too, or backpressure has nowhere to surface.
PORT_ACCEPTED = "accepted"
PORT_REJECTED = "rejected"
PORT_INVALID_TARGET = "invalid_target"
PORT_UNKNOWN_DATA = "unknown_data"

PORT_VALID = "valid"
PORT_INVALID = "invalid"

# Recorded outcomes, for the developer-mode tap only. `PORT_SENT` marks the attempt,
# written before delivery so the log keeps causal order; a failure adds a second record
# carrying its refusal. `PORT_NO_HANDLER` is not an admission outcome -- the send raises
# -- but it is worth seeing in a trace.
PORT_SENT = "sent"
PORT_NO_HANDLER = "no_handler"

# The Orchestrator's own address. A frontend sends its requests here rather than
# writing to a plane, so inbound traffic is addressed the same way everything else is.
# Stable rather than assigned: a frontend has to be able to name it before it has been
# told anything, which is the opposite of an interface id.
ORCHESTRATOR_TARGET = "orchestrator"


def _is_port_data_type(value: Any) -> bool:
    """Return whether *value* is a string-valued receiver contract member."""

    return isinstance(value, Enum) and isinstance(value.value, str)


class PortPackage(dict[str, Any]):
    """The one addressed package envelope used by every participant.

    Runtime packages use only `data_type` and `data`. Frontend workflow packages put
    their typed payload and correlation metadata inside `data`; these convenience
    properties expose those conventional fields without introducing a second
    envelope.
    """

    @property
    def data_type(self) -> Enum:
        """Return the receiver-owned enum member selecting the handler."""

        return self["data_type"]

    @property
    def data(self) -> dict[str, Any]:
        """Return this package's data object."""

        return self["data"]

    @property
    def payload(self) -> Any:
        """Return the typed workflow payload when this is a workflow package."""

        return self.data.get("payload")

    @property
    def source(self) -> Any:
        """Return the semantic workflow producer, if one was recorded."""

        return self.data.get("source")

    @property
    def signature(self) -> str | None:
        """Return lifecycle correlation carried by a workflow package."""

        value = self.data.get("signature")
        return value if isinstance(value, str) else None

    @property
    def session_id(self) -> str | None:
        """Return session correlation carried by a workflow package."""

        value = self.data.get("session_id")
        return value if isinstance(value, str) else None

    @property
    def final(self) -> bool | None:
        """Return whether this workflow package closes its request."""

        value = self.data.get("final")
        return value if isinstance(value, bool) else None

    def copy(self) -> "PortPackage":
        """Copy the envelope while preserving its package behavior."""

        return PortPackage({"data_type": self.data_type, "data": dict(self.data)})

    def to_dict(self) -> dict[str, Any]:
        """Return a recursively serializable package view for logs and bridges."""

        return {
            "data_type": self.data_type.value,
            "data": _package_value(self.data),
        }


def _package_value(value: Any) -> Any:
    """Serialize nested package values without changing in-process delivery."""

    if is_dataclass(value):
        return {
            item.name: _package_value(getattr(value, item.name))
            for item in dataclass_fields(value)
            if getattr(value, item.name) is not None
        }
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, tuple):
        return tuple(_package_value(item) for item in value)
    if isinstance(value, list):
        return [_package_value(item) for item in value]
    if isinstance(value, dict):
        return {str(key): _package_value(item) for key, item in value.items()}
    return value


def build_package(data_type: Enum, **data: Any) -> PortPackage:
    """Build one package using a receiver-owned port data type."""

    if not _is_port_data_type(data_type):
        raise TypeError("data_type must be a string-valued PortDataType enum member")
    return PortPackage({"data_type": data_type, "data": dict(data)})


def read_package(payload: Any) -> tuple[Enum | None, dict[str, Any]]:
    """Return ``(data_type, data)`` or ``(None, {})`` for a malformed package."""

    if not isinstance(payload, dict):
        return None, {}
    data_type = payload.get("data_type")
    data = payload.get("data")
    if not _is_port_data_type(data_type) or not isinstance(data, dict):
        return None, {}
    return data_type, data


class InterfaceEndpoint:
    """A port target that is a frontend rather than a runtime.

    The frontend participates in the same conduit as everything else, so it has to be
    addressable the same way. It satisfies exactly the one method `Port` calls, which
    is why `Port` needs no idea that interfaces exist -- it resolves a target and
    queues to it, and what happens next is the target's business.

    Where a runtime queues into an inbox and wakes a worker, this hands the package to
    the frontend's delivery channel. `runtime_id` exists so the endpoint answers to
    the same attribute a `RuntimeObject` would when something inspects a target.
    """

    class PortDataType(str, Enum):
        """Workflow packages an attached frontend endpoint accepts."""

        # Inbound request copies are accepted only for developer activity tracing.
        WORKSPACE_INIT = "request.workspace.init"
        ORCHESTRATOR_TERMINATE = "request.orchestrator.terminate"
        ORCHESTRATOR_STATUS_REQUEST = "request.orchestrator.status"
        SESSION_CREATE = "request.session.create"
        SESSION_LIST = "request.session.list"
        SESSION_RESUME = "request.session.resume"
        SESSION_CONFIG_UPDATE = "request.session.update_config"
        SESSION_STOP = "request.session.stop"
        RUN_MESSAGE = "request.run.message"
        RUN_STOP = "request.run.stop"
        RUN_COMPACT = "request.run.compact"
        SECRET_SET = "request.secret.set"
        SECRET_STATUS_REQUEST = "request.secret.status"
        TOOL_CONFIRM = "request.tool.confirm"
        RUNTIME_LIST = "request.runtime.list"
        RUNTIME_STATUS_REQUEST = "request.runtime.status"
        RUNTIME_CANCEL = "request.runtime.cancel"
        RUNTIME_INSTRUCTION = "request.runtime.instruction"
        RUNTIME_SUBSCRIBE = "request.runtime.subscribe"
        TEMP_STATUS_REQUEST = "request.temp.status"
        TEMP_CLEANUP = "request.temp.cleanup"
        SHELL_JOBS_RECOVER = "request.shell_jobs.recover"
        COST_TODAY = "request.cost.today"
        TOOL_EXEC = "request.tool.exec"

        ACCEPTED = "signal.accepted"
        ERROR = "signal.error"
        WORKSPACE_STATUS = "signal.workspace.status"
        ORCHESTRATOR_STATUS = "signal.orchestrator.status"
        SECRET_STATUS = "signal.secret.status"
        SESSION_STATUS = "signal.session.status"
        SESSION_UPDATED = "signal.session.updated"
        RUN_STATUS = "signal.run.status"
        AGENT_INFERENCE = "signal.agent.inference"
        AGENT_INSTRUCTION = "signal.agent.instruction"
        TOOL_CALL_REQUESTED = "signal.tool.call_requested"
        TOOL_STARTED = "signal.tool.started"
        TOOL_COMPLETED = "signal.tool.completed"
        TOOL_FAILED = "signal.tool.failed"
        SHELL_JOB_STARTED = "signal.shell_job.started"
        SHELL_JOB_COMPLETED = "signal.shell_job.completed"
        SUBAGENT_STARTED = "signal.subagent.started"
        SUBAGENT_COMPLETED = "signal.subagent.completed"
        SUBAGENT_YIELDED = "signal.subagent.yielded"
        SUBAGENT_ITERATION_LIMIT = "signal.subagent.iteration_limit"
        SUBAGENT_FAILED = "signal.subagent.failed"
        RUNTIME_CONTROL = "signal.runtime.control"
        RUNTIME_SUBSCRIPTION = "signal.runtime.subscription"
        RUNTIME_UPDATED = "signal.runtime.updated"
        TEMP_STORAGE_STATUS = "signal.temp.status"
        SHELL_JOBS_RECOVERY = "signal.shell_jobs.recovery"
        TASK_FLOW_UPDATED = "signal.task_flow.updated"
        TOPIC_UPDATED = "signal.topic.updated"
        MEMORY_INTEGRATION = "signal.memory.integration"

        SESSION_CATALOG = "info.session.catalog"
        SESSION_RESUMED = "info.session.resumed"
        RUN_RESPONSE = "info.run.response"
        INTERFACE_ATTACHED = "info.interface.attached"
        RUNTIME_CATALOG = "info.runtime.catalog"
        RUNTIME_STATUS = "info.runtime.status"
        AGENT_MESSAGE = "info.agent.message"
        COST_REPORT = "info.cost.report"

        STREAM_CHUNK = "stream.chunk"

        @property
        def closes_request(self) -> bool:
            """Return whether this data type normally closes its request."""

            return self.name in {
                "ERROR",
                "WORKSPACE_STATUS",
                "ORCHESTRATOR_STATUS",
                "SECRET_STATUS",
                "SESSION_STATUS",
                "SESSION_CATALOG",
                "SESSION_RESUMED",
                "RUN_RESPONSE",
                "INTERFACE_ATTACHED",
                "RUNTIME_CATALOG",
                "RUNTIME_STATUS",
                "RUNTIME_SUBSCRIPTION",
                "TEMP_STORAGE_STATUS",
                "SHELL_JOBS_RECOVERY",
                "COST_REPORT",
            }

    __slots__ = ("_interface_id", "_deliver")

    def __init__(
        self,
        interface_id: str,
        deliver: Callable[[str, dict[str, Any], str], None],
    ) -> None:
        """Bind this endpoint to its identity and its delivery channel.

        `deliver` is called with this endpoint's own id, the package, and the id of
        whoever sent it — verified, because `Port` stamps it from the identity it was
        bound to rather than reading it out of the package.
        """

        self._interface_id = interface_id
        self._deliver = deliver

    @property
    def runtime_id(self) -> str:
        """Return this endpoint's identity, named as a target's identity is."""

        return self._interface_id

    def queue_instruction(
        self,
        instruction: RuntimeInstruction,
        *,
        on_queued: Callable[[], None] | None = None,
        notify: bool = True,
    ) -> None:
        """Hand one package to the frontend.

        There is no inbox and nothing to wake: a frontend is always listening, so
        `notify` has nothing to announce and delivery is the whole of acceptance.
        """

        _ = notify
        payload = instruction.payload
        if isinstance(payload, PortPackage):
            delivered = payload.copy()
        elif isinstance(payload, dict):
            delivered = PortPackage(payload)
        else:
            delivered = {"payload": payload}
        self._deliver(
            self._interface_id,
            delivered,
            instruction.source,
        )
        if on_queued is not None:
            on_queued()


class OrchestratorEndpoint(InterfaceEndpoint):
    """The addressed frontend-facing endpoint owned by the orchestrator."""

    class PortDataType(str, Enum):
        """Workflow request packages the orchestrator endpoint accepts."""

        WORKSPACE_INIT = "request.workspace.init"
        ORCHESTRATOR_TERMINATE = "request.orchestrator.terminate"
        ORCHESTRATOR_STATUS_REQUEST = "request.orchestrator.status"
        SESSION_CREATE = "request.session.create"
        SESSION_LIST = "request.session.list"
        SESSION_RESUME = "request.session.resume"
        SESSION_CONFIG_UPDATE = "request.session.update_config"
        SESSION_STOP = "request.session.stop"
        RUN_MESSAGE = "request.run.message"
        RUN_STOP = "request.run.stop"
        RUN_COMPACT = "request.run.compact"
        SECRET_SET = "request.secret.set"
        SECRET_STATUS_REQUEST = "request.secret.status"
        TOOL_CONFIRM = "request.tool.confirm"
        RUNTIME_LIST = "request.runtime.list"
        RUNTIME_STATUS_REQUEST = "request.runtime.status"
        RUNTIME_CANCEL = "request.runtime.cancel"
        RUNTIME_INSTRUCTION = "request.runtime.instruction"
        RUNTIME_SUBSCRIBE = "request.runtime.subscribe"
        TEMP_STATUS_REQUEST = "request.temp.status"
        TEMP_CLEANUP = "request.temp.cleanup"
        SHELL_JOBS_RECOVER = "request.shell_jobs.recover"
        COST_TODAY = "request.cost.today"

        @property
        def is_emergency(self) -> bool:
            """Return whether this request belongs on the emergency queue."""

            return self in {
                self.ORCHESTRATOR_TERMINATE,
                self.RUN_STOP,
                self.RUNTIME_CANCEL,
            }

    __slots__ = ()


def _supports_data_type(target: Any, data_type: Enum) -> bool:
    """Return whether the resolved receiver publicly declares *data_type*.

    Runtime addresses resolve to a `RuntimeObject`, but the receiver contract belongs
    to its domain module. Endpoint addresses resolve directly to their receiver.
    Enum-class identity is checked rather than the member's string value, so one
    receiver cannot accidentally accept another receiver's similarly named member.
    """

    receiver = getattr(target, "module", target)
    enum_type = getattr(type(receiver), "PortDataType", None)
    return (
        isinstance(enum_type, type)
        and issubclass(enum_type, Enum)
        and isinstance(data_type, enum_type)
    )


class Port:
    """A pipe to one runtime. Held by a sender, resolved by the Orchestrator."""

    __slots__ = ("_target_id", "_resolve", "_observe", "_source_id")

    def __init__(
        self,
        target_id: str,
        resolve: Callable[[], RuntimeObject | None],
        observe: Callable[[str, str, dict[str, Any], str], None] | None = None,
        source_id: str = "",
    ) -> None:
        """Store both ends of the pipe and the Orchestrator-owned resolver.

        `source_id` is who is sending. It is not used for routing — the resolver
        already decided that — but a record of traffic that names only the receiver
        describes half of each exchange, so the observer is told both ends.
        """

        self._target_id = target_id
        self._resolve = resolve
        self._observe = observe
        self._source_id = source_id

    @property
    def target_id(self) -> str:
        """Return the runtime this port delivers to."""

        return self._target_id

    def status(self) -> str:
        """Return whether the target is still reachable."""

        return PORT_VALID if self._resolve() is not None else PORT_INVALID

    def send(
        self,
        package: dict[str, Any],
        *,
        on_queued: Callable[[], None] | None = None,
    ) -> str:
        """Deliver one package, returning an admission outcome.

        Admission never depends on the target being busy: a busy runtime takes the
        package into its inbox and applies it at its next safe checkpoint, and an idle
        one is woken. Refusal means the package was malformed, the target is gone, or
        its inbox is full.

        `on_queued` runs once the package is in the target's inbox and **before** the
        target is woken, so a caller that must say something first — emitting a
        request's handshake, say — can be sure the receiver has not already acted. The
        return value cannot serve for that: waking happens before `send` returns, so by
        then the target may have run. If `on_queued` raises, the package is removed
        again and nothing is delivered.
        """

        data_type, data = read_package(package)
        if data_type is None:
            self._record(package, PORT_UNKNOWN_DATA)
            return PORT_UNKNOWN_DATA
        runtime = self._resolve()
        if runtime is None:
            self._record(package, PORT_INVALID_TARGET)
            return PORT_INVALID_TARGET
        if not _supports_data_type(runtime, data_type):
            self._record(package, PORT_UNKNOWN_DATA)
            return PORT_UNKNOWN_DATA
        # A report about a request names it `signature_id`; other packages carry a
        # plain `signature`. Either identifies the inbox entry.
        signature = data.get("signature") or data.get("signature_id")
        if not isinstance(signature, str) or not signature:
            signature = new_message_id("sig_port")
        # Recorded *before* delivery, deliberately. Delivery can be synchronous, and a
        # woken worker can emit its own traffic immediately, so recording afterwards
        # would let a reply appear in the log ahead of the message that caused it. A
        # send that then fails gets a second record saying so.
        # `on_queued` is the *caller's* code. If it raises, the target rolls the package
        # back and re-raises — and a `RuntimeError` from it would otherwise be caught
        # below and reported as `invalid_target`, which is the same lie
        # `NotImplementedError` used to tell: the target was reachable and took the
        # package. Remembering that the failure came from here keeps it the caller's.
        callers_failure = False

        def announce() -> None:
            nonlocal callers_failure
            if on_queued is None:
                return
            try:
                on_queued()
            except BaseException:
                callers_failure = True
                raise

        self._record(package, PORT_SENT)
        try:
            runtime.queue_instruction(
                RuntimeInstruction(
                    signature,
                    package.copy()
                    if isinstance(package, PortPackage)
                    else PortPackage(package),
                    self._source_id,
                ),
                on_queued=announce if on_queued is not None else None,
            )
        except RuntimeMailboxFullError:
            self._record(package, PORT_REJECTED)
            return PORT_REJECTED
        except NotImplementedError:
            # `NotImplementedError` subclasses `RuntimeError`, so it would otherwise be
            # reported as `invalid_target` — which is a lie. The target exists and was
            # reached; it has no handler for this package. That is a gap in the code,
            # not an admission outcome, so it propagates to whoever wrote the send.
            self._record(package, PORT_NO_HANDLER)
            raise
        except (RuntimeError, KeyError):
            if callers_failure:
                self._record(package, PORT_NO_HANDLER)
                raise
            self._record(package, PORT_INVALID_TARGET)
            return PORT_INVALID_TARGET
        return PORT_ACCEPTED

    def _record(self, package: dict[str, Any], outcome: str) -> None:
        """Offer one send to the observer, never letting it affect the send.

        Refusals are recorded too. They used to return before the tap was reached, so
        the one line a debug log most wants — a message to a target that is gone — was
        the one line missing.
        """

        if self._observe is None:
            return
        try:
            self._observe(self._source_id, self._target_id, package, outcome)
        except Exception:  # noqa: BLE001
            pass


class OrchestratorIO:
    """Hand out ports. The Orchestrator owns every runtime, so it owns every route."""

    def __init__(
        self,
        resolve: Callable[[str], RuntimeObject | None],
        find_by_kind: Callable[[str, str], RuntimeObject | None],
        observe: Callable[[str, str, dict[str, Any], str], None] | None = None,
        create_of_kind: Callable[[str, str], RuntimeObject | None] | None = None,
    ) -> None:
        """Store the Orchestrator-owned lookups this conduit routes through."""

        self._resolve = resolve
        self._find_by_kind = find_by_kind
        self._observe = observe
        self._create_of_kind = create_of_kind

    ORCHESTRATOR_SOURCE = ORCHESTRATOR_TARGET

    def get_port(self, target_id: str, source_id: str | None = None) -> Port:
        """Return a port to one known runtime or interface.

        The port is always returned: a target that disappears later reports `invalid`
        from `status()` and refuses sends, rather than failing at acquisition time.

        This is the Orchestrator's own entry point, so a send through it is recorded
        as coming from the Orchestrator unless a `source_id` says otherwise. A
        *runtime* reaches the conduit through `for_runtime`, which binds it to that
        runtime's identity.
        """

        return Port(
            target_id,
            lambda: self._resolve(target_id),
            self._observe,
            source_id or self.ORCHESTRATOR_SOURCE,
        )

    def for_runtime(self, runtime_id: str) -> "RuntimeConduit":
        """Return the conduit as one runtime sees it.

        Routing context — which session a capability lookup resolves within — is
        derived from the bound identity, never passed in per call. A runtime that
        could name the session could name someone else's.
        """

        return RuntimeConduit(runtime_id, self)

    def _find_for(self, source_runtime_id: str, runtime_kind: str) -> Port | None:
        """Resolve a capability on behalf of one runtime. Called by its conduit."""

        runtime = self._find_by_kind(runtime_kind, source_runtime_id)
        if runtime is None:
            return None
        return self.get_port(runtime.runtime_id, source_runtime_id)

    def _create_for(self, source_runtime_id: str, runtime_kind: str) -> str | None:
        """Create one runtime on behalf of a caller and return its id."""

        if self._create_of_kind is None:
            return None
        runtime = self._create_of_kind(runtime_kind, source_runtime_id)
        return runtime.runtime_id if runtime is not None else None

    def _port_for_runtime(self, source_runtime_id: str, target_id: str) -> Port:
        """Return a port one runtime holds to another, named by id.

        **No lineage or session filter.** There was one, and it did not earn its place.

        It cannot be reached by guessing: a runtime id is `uuid4().hex[:12]`, and a
        session's transcript only ever names that session's own runtimes. The only way
        to hold another session's id is to read it off disk — and anything that can read
        `runtimes/*.json` can read `sessions/*/session.json`, which is the transcript
        itself.
        A filter here withholds an address from someone already holding the data the
        address leads to.

        What it cost was concrete. Identity is a process-lifetime fact: the shared tool
        runtime is recreated with a new id on every start, so after a restart it could
        no longer address a job it had created — reported as `invalid`, indistinguishable
        from "gone". Ownership that matters is checked where it is durable, against the
        manifest (`require_session_job`), and that check survives restarts.

        One thing this *does* still refuse: an **interface**. That is not isolation
        between peers, it is a different rule — only the Orchestrator holds interface
        ports, so a runtime cannot write to the user's screen without passing through
        the one place that can watch what is said. An interface endpoint carries no
        `record`, which is exactly what distinguishes it here.
        """

        def resolve() -> RuntimeObject | None:
            target = self._resolve(target_id)
            if target is None or getattr(target, "record", None) is None:
                return None
            return target

        return Port(target_id, resolve, self._observe, source_runtime_id)


class RuntimeConduit:
    """The port conduit bound to one runtime's identity.

    A runtime is handed this, not `OrchestratorIO`. Because the source identity is
    fixed at hand-out time rather than supplied per call, a runtime cannot ask for a
    capability as though it belonged to another session.
    """

    __slots__ = ("_runtime_id", "_io")

    def __init__(self, runtime_id: str, io: OrchestratorIO) -> None:
        """Bind this conduit to the runtime that will send through it."""

        self._runtime_id = runtime_id
        self._io = io

    @property
    def runtime_id(self) -> str:
        """Return the runtime this conduit sends on behalf of."""

        return self._runtime_id

    def get_port(self, target_id: str) -> Port:
        """Return a port to one runtime, named by id.

        The sender identity is still fixed at hand-out time, so traffic is attributable
        and a runtime cannot ask for a capability as though it belonged to another
        session. What it does *not* do is filter which ids may be named — see
        `_port_for_runtime` for why that filter was removed.
        """

        return self._io._port_for_runtime(self._runtime_id, target_id)

    def get_any_port(self, runtime_kind: str) -> Port | None:
        """Return a port to a runtime of one kind: idle first, else any, else created.

        This is how a request reaches a capability rather than an instance: the sender
        names what it needs, and the Orchestrator decides which instance serves it —
        within the sending runtime's own session.

        Use this for kinds that serve many requests. For a kind whose runtime carries
        exactly one piece of work, the "else any" fallback would hand a second job to a
        runtime already running one; ask `create_runtime` instead and address the
        result by id.
        """

        return self._io._find_for(self._runtime_id, runtime_kind)

    def create_runtime(self, runtime_kind: str) -> str | None:
        """Create one runtime of a kind and return its id, or None if it could not be.

        The explicit door, for work that needs a runtime of its own. The caller keeps
        the returned id and reaches it with `get_port`, which never creates anything —
        so a caller that changes its mind between creating and sending has one runtime
        to dispose of, named and known, rather than an anonymous orphan.
        """

        return self._io._create_for(self._runtime_id, runtime_kind)
