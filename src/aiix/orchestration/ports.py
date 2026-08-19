"""Ports: the single conduit runtimes use to reach one another.

A runtime never holds a reference to another runtime. It asks the Orchestrator for a
*port* — a pipe to a target — and sends packages through it. Every send therefore
passes through Orchestrator-owned code, which is what makes the traffic observable and
what keeps a model-authored runtime from addressing a target it was not given.

A package is deliberately small:

    {"name": "<what the target should parse this as>", "data": { }}

`name` is the topic the receiving runtime dispatches on. `data` is that topic's
content. Sending is admission only: the return value says whether the target took the
package, never what became of the work. Completion travels as later packages carrying
the same signature.
"""

from __future__ import annotations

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

# The Orchestrator's own address. A frontend sends its requests here rather than
# writing to a plane, so inbound traffic is addressed the same way everything else is.
# Stable rather than assigned: a frontend has to be able to name it before it has been
# told anything, which is the opposite of an interface id.
ORCHESTRATOR_TARGET = "orchestrator"


def build_package(name: str, **data: Any) -> dict[str, Any]:
    """Build one package in the wire shape every port expects."""

    return {"name": name, "data": dict(data)}


def read_package(payload: Any) -> tuple[str, dict[str, Any]]:
    """Return ``(name, data)`` for a package, or ``("", {})`` if it is not one."""

    if not isinstance(payload, dict):
        return "", {}
    name = payload.get("name")
    data = payload.get("data")
    if not isinstance(name, str) or not isinstance(data, dict):
        return "", {}
    return name, data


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

    __slots__ = ("_interface_id", "_deliver")

    def __init__(
        self,
        interface_id: str,
        deliver: Callable[[str, dict[str, Any]], None],
    ) -> None:
        """Bind this endpoint to its identity and its delivery channel."""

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
        self._deliver(
            self._interface_id,
            dict(payload) if isinstance(payload, dict) else {"payload": payload},
        )
        if on_queued is not None:
            on_queued()


class Port:
    """A pipe to one runtime. Held by a sender, resolved by the Orchestrator."""

    __slots__ = ("_target_id", "_resolve", "_observe", "_source_id")

    def __init__(
        self,
        target_id: str,
        resolve: Callable[[], RuntimeObject | None],
        observe: Callable[[str, str, dict[str, Any]], None] | None = None,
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

    def send(self, package: dict[str, Any]) -> str:
        """Deliver one package, returning an admission outcome.

        Admission never depends on the target being busy: a busy runtime takes the
        package into its inbox and applies it at its next safe checkpoint, and an idle
        one is woken. Refusal means the package was malformed, the target is gone, or
        its inbox is full.
        """

        name, data = read_package(package)
        if not name:
            return PORT_UNKNOWN_DATA
        runtime = self._resolve()
        if runtime is None:
            return PORT_INVALID_TARGET
        # A report about a request names it `signature_id`; other packages carry a
        # plain `signature`. Either identifies the inbox entry.
        signature = data.get("signature") or data.get("signature_id")
        if not isinstance(signature, str) or not signature:
            signature = new_message_id("sig_port")
        if self._observe is not None:
            try:
                self._observe(self._source_id, self._target_id, package)
            except Exception:  # noqa: BLE001
                pass
        try:
            runtime.queue_instruction(RuntimeInstruction(signature, dict(package)))
        except RuntimeMailboxFullError:
            return PORT_REJECTED
        except NotImplementedError:
            # `NotImplementedError` subclasses `RuntimeError`, so it would otherwise be
            # reported as `invalid_target` — which is a lie. The target exists and was
            # reached; it has no handler for this package. That is a gap in the code,
            # not an admission outcome, so it propagates to whoever wrote the send.
            raise
        except (RuntimeError, KeyError):
            return PORT_INVALID_TARGET
        return PORT_ACCEPTED


class OrchestratorIO:
    """Hand out ports. The Orchestrator owns every runtime, so it owns every route."""

    def __init__(
        self,
        resolve: Callable[[str], RuntimeObject | None],
        find_by_kind: Callable[[str, str], RuntimeObject | None],
        observe: Callable[[str, str, dict[str, Any]], None] | None = None,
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

    def _port_within_session(self, source_runtime_id: str, target_id: str) -> Port:
        """Return a port that only resolves targets in the asking runtime's session.

        Naming a target by id is the one place a runtime supplies an address, so it
        is the one place an address can be guessed. A cross-session target resolves to
        nothing, which the port reports as `invalid` — the same answer a caller gets
        for a target that no longer exists, and the same conclusion follows: it cannot
        be reached.
        """

        def resolve() -> RuntimeObject | None:
            target = self._resolve(target_id)
            source = self._resolve(source_runtime_id)
            if target is None or source is None:
                return None
            # Both ends must be runtimes in one session. A target with no record is
            # not a runtime -- an interface endpoint, say -- and a runtime does not
            # address the frontend directly: the Orchestrator observes runtime traffic
            # and broadcasts it there. Leaving this open would let any runtime write
            # to the user's screen without passing through anything that can watch it.
            source_record = getattr(source, "record", None)
            target_record = getattr(target, "record", None)
            if source_record is None or target_record is None:
                return None
            if source_record.session_id != target_record.session_id:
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
        """Return a port to one runtime in this conduit's own session.

        Unlike the Orchestrator's own `get_port`, this is scoped: a target belonging
        to another session resolves to nothing and the port reports `invalid`.
        """

        return self._io._port_within_session(self._runtime_id, target_id)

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
