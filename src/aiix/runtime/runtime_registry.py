"""Orchestrator-owned index of active runtime objects."""

from __future__ import annotations

import queue
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from aiix.domain.models import (
    RUNTIME_TERMINAL_STATUSES,
    SESSION_HOST_RUNTIME_KINDS,
    RuntimeRecord,
)
from aiix.domain.protocol import new_message_id, utc_now_iso
from aiix.runtime.runtime_object import RuntimeModule, RuntimeObject, RuntimeSnapshot
from aiix.runtime.runtime_retention import RuntimeArtifactGuard
from aiix.runtime.runtime_scheduler import (
    RuntimeAdmission,
    RuntimeAdmissionError,
    RuntimeScheduler,
)
from aiix.storage.base import RuntimeRepository


@dataclass(slots=True, frozen=True)
class RuntimeReconciliationEntry:
    """Describe one orphaned runtime lifecycle repaired during startup."""

    runtime_id: str
    runtime_kind: str
    session_id: str | None
    previous_status: str
    status: str
    action: str
    reconciled_at: str


@dataclass(slots=True, frozen=True)
class RuntimeReconciliationReport:
    """Summarize the durable reconciliation completed before admission."""

    reconciled_at: str
    entries: tuple[RuntimeReconciliationEntry, ...]

    @property
    def count(self) -> int:
        """Return the number of orphaned lifecycle records repaired."""

        return len(self.entries)


class RuntimeRegistry:
    """Index runtime wrappers while leaving supervision inside each wrapper."""

    def __init__(
        self,
        repository: RuntimeRepository,
        artifact_root_for_session: Callable[[str | None], Path],
        scheduler: RuntimeScheduler | None = None,
        conduit_factory: Callable[[str], Any] | None = None,
    ) -> None:
        """Store persistence and artifact roots used by owned runtimes.

        `conduit_factory` mints the port conduit each new runtime holds, bound to that
        runtime's id. A registry built without one produces runtimes that cannot reach
        anyone — correct for read-only compositions, which have nothing to reach.
        """

        self._repository = repository
        self._conduit_factory = conduit_factory
        self._artifact_root_for_session = artifact_root_for_session
        self.scheduler = scheduler or RuntimeScheduler()
        self.artifact_guard = RuntimeArtifactGuard()
        self._lock = threading.RLock()
        self._objects: dict[str, RuntimeObject] = {}
        self._creating: set[str] = set()
        self._subscribers: list[Callable[[RuntimeSnapshot], None]] = []
        self._updates: queue.Queue[RuntimeSnapshot | None] = queue.Queue()
        self._notifier: threading.Thread | None = None
        self._closed = False
        self._startup_reconciliation = RuntimeReconciliationReport(
            reconciled_at=utc_now_iso(),
            entries=(),
        )

    @property
    def startup_reconciliation(self) -> RuntimeReconciliationReport:
        """Return the immutable result of the latest startup repair pass."""

        with self._lock:
            return self._startup_reconciliation

    def reconcile_startup(self) -> RuntimeReconciliationReport:
        """Persist orphaned in-process runtimes as lost before new admission.

        A newly constructed registry has no live executors. Every nonterminal
        lifecycle record therefore belongs to a prior process, so the default answer
        is `lost`.

        Session hosts are marked lost here and then rehydrated as fresh idle wrappers
        by the orchestrator. Every per-request runtime stays lost; replaying subagent
        inference would repeat provider and tool effects. Durable shell jobs are
        recovered on request by their shared manager and never appear in this
        record list.
        """

        with self._lock:
            if self._objects:
                raise RuntimeError(
                    "Startup reconciliation must run before runtime registration."
                )
            timestamp = utc_now_iso()
            entries: list[RuntimeReconciliationEntry] = []
            for record in self._repository.list_active():
                previous_status = record.status
                record.status = "lost"
                # Nobody accounted for this end, whatever was requested before the
                # previous process died.
                record.end_reason = None
                record.updated_at = timestamp
                self._repository.save(record)
                entries.append(
                    RuntimeReconciliationEntry(
                        runtime_id=record.runtime_id,
                        runtime_kind=record.runtime_kind,
                        session_id=record.session_id,
                        previous_status=previous_status,
                        status="lost",
                        action=(
                            "reset_host"
                            if record.runtime_kind in SESSION_HOST_RUNTIME_KINDS
                            else "mark_lost"
                        ),
                        reconciled_at=timestamp,
                    )
                )
            report = RuntimeReconciliationReport(
                reconciled_at=timestamp,
                entries=tuple(entries),
            )
            self._startup_reconciliation = report
            return report

    def reparent(
        self,
        runtime_id: str,
        parent_runtime_id: str,
        session_id: str | None = None,
    ) -> None:
        """Record which runtime one piece of work reports to, and whose session it is.

        `parent_runtime_id` means the runtime that is waiting, not the one that called
        the constructor. Work is created through the conduit of whichever runtime
        happened to be executing, but the requester is usually someone else — and
        startup reconciliation writes a lost-work notice into the *parent's*
        transcript, so getting this wrong files that notice where nothing reads it.

        `session_id` binds the same way and for the same reason. A runtime is created
        through the conduit of whoever was executing, and that runtime may belong to no
        session at all — the shared tool runtime does not (`D7`). Work that *is*
        session-scoped therefore learns its session from its own spec, at the moment it
        learns its reporter.

        `created_by_runtime_id` is deliberately left alone. The creator holds a port to
        what it created and may still have work to send it — a subagent is created by a
        tool runtime, re-parented to the agent, and only *then* told to proceed. Moving
        both would revoke that port halfway through the handshake.
        """

        if not runtime_id or not parent_runtime_id:
            return
        runtime = self.get(runtime_id)
        record = runtime.record if runtime is not None else self._repository.load(runtime_id)
        if record is None:
            return
        changed = False
        if record.parent_runtime_id != parent_runtime_id:
            record.parent_runtime_id = parent_runtime_id
            changed = True
        # Bound once, never moved. Work learns its session when its spec arrives, so
        # filling an empty field is expected -- but a runtime that could *change*
        # session could carry its history into another one, and anything reasoning
        # about "whose work is this" would be reasoning about a moving answer.
        if session_id and not record.session_id:
            record.session_id = session_id
            changed = True
        elif session_id and record.session_id != session_id:
            raise ValueError(
                f"Runtime {runtime_id} belongs to session {record.session_id}; "
                f"it cannot be rebound to {session_id}."
            )
        if not changed:
            return
        self._repository.save(record)

    def create(
        self,
        *,
        runtime_kind: str,
        session_id: str | None,
        module: RuntimeModule,
        runtime_id: str | None = None,
        parent_runtime_id: str | None = None,
        signature: str | None = None,
        max_operations: int = 1,
        max_instructions: int | None = None,
        max_requests: int | None = None,
        persistent: bool = True,
        admission_timeout: float | None = 0.0,
    ) -> RuntimeObject:
        """Create and register one orchestrator-owned runtime wrapper."""

        resolved_id = runtime_id or new_message_id(f"runtime_{runtime_kind}")
        with self._lock:
            if self._closed:
                raise RuntimeError("Runtime registry is shut down.")
            existing = self._objects.get(resolved_id)
            if existing is not None:
                return existing
            if resolved_id in self._creating:
                raise RuntimeAdmissionError(
                    RuntimeAdmission.rejected(
                        "duplicate_runtime",
                        f"Runtime creation is already active: {resolved_id}",
                        retryable=True,
                    )
                )
            self._creating.add(resolved_id)
        runtime_lease = None
        try:
            admission, runtime_lease = self.scheduler.acquire_runtime(
                resolved_id,
                session_id,
                parent_runtime_id,
                timeout=admission_timeout,
            )
            if not admission or runtime_lease is None:
                raise RuntimeAdmissionError(admission)
            timestamp = utc_now_iso()
            stored = self._repository.load(resolved_id)
            record = stored or RuntimeRecord(
                runtime_id=resolved_id,
                runtime_kind=runtime_kind,
                session_id=session_id,
                parent_runtime_id=parent_runtime_id,
                # At creation the creator *is* the parent. `reparent` moves the parent
                # to whoever the work reports to; this stays put, because it is what a
                # caller's port to the runtime it created is checked against.
                created_by_runtime_id=parent_runtime_id,
                signature=signature,
                status="idle",
                created_at=timestamp,
                updated_at=timestamp,
            )
            if record.runtime_kind != runtime_kind or record.session_id != session_id:
                raise ValueError(
                    f"Runtime identity collision for '{resolved_id}'."
                )
            runtime = RuntimeObject(
                record=record,
                module=module,
                repository=self._repository,
                artifact_root_for_session=self._artifact_root_for_session,
                max_operations=max_operations,
                max_instructions=(
                    max_instructions
                    or self.scheduler.limits.max_instructions_per_runtime
                ),
                max_requests=(
                    max_requests or self.scheduler.limits.max_requests_per_runtime
                ),
                persistent=persistent,
                scheduler=self.scheduler,
                runtime_lease=runtime_lease,
                artifact_guard=self.artifact_guard,
                on_update=self._notify_subscribers,
                conduit=(
                    self._conduit_factory(resolved_id)
                    if self._conduit_factory is not None
                    else None
                ),
            )
            with self._lock:
                self._objects[resolved_id] = runtime
        except BaseException:
            if runtime_lease is not None:
                runtime_lease.release()
            raise
        finally:
            with self._lock:
                self._creating.discard(resolved_id)
        self._notify_subscribers(runtime.check_status())
        return runtime

    def get(self, runtime_id: str) -> RuntimeObject | None:
        """Return one active runtime wrapper if registered."""

        with self._lock:
            return self._objects.get(runtime_id)

    def snapshot(self, runtime_id: str) -> RuntimeSnapshot | RuntimeRecord | None:
        """Return live status or the stored lifecycle record."""

        runtime = self.get(runtime_id)
        if runtime is not None:
            return runtime.check_status()
        return self._repository.load(runtime_id)

    def owning_session_id(self, runtime_id: str) -> str | None:
        """Return the session whose work one runtime is doing, or None.

        A runtime that carries a session answers for itself. A runtime created before
        its package supplied session ownership follows its parent. The orchestrator's
        shared shell execution runtime has no ancestor and no session.

        Used wherever a session-scoped decision is made about a runtime that may not
        have one: routing permission, lifecycle projection. Both used to read
        `session_id` directly and silently stopped matching when it became `None`.
        """

        seen: set[str] = set()
        current: str | None = runtime_id
        while current and current not in seen:
            seen.add(current)
            state = self.snapshot(current)
            if state is None:
                return None
            if state.session_id:
                return state.session_id
            current = state.parent_runtime_id
        return None

    def list_session(self, session_id: str) -> tuple[RuntimeObject, ...]:
        """Return active wrappers the session itself scopes.

        Agent kinds only, now that a session scopes agent runtimes and nothing else.
        The shared shell execution runtime carries no session and does not appear.
        """

        with self._lock:
            return tuple(
                runtime
                for runtime in self._objects.values()
                if runtime.record.session_id == session_id
            )

    def list_session_tree(self, session_id: str) -> tuple[RuntimeObject, ...]:
        """Return the session's runtimes and everything they own, transitively.

        Start from session-scoped agents and follow runtime ownership outward.
        `parent_runtime_id` is who work reports to; `created_by_runtime_id` is who
        created the runtime.
        """

        with self._lock:
            everything = list(self._objects.values())
        owned = {
            runtime.runtime_id
            for runtime in everything
            if runtime.record.session_id == session_id
        }
        # A tree of any realistic depth closes in a couple of passes; the bound is
        # simply the point past which nothing new can be reachable.
        for _ in range(len(everything)):
            grown = {
                runtime.runtime_id
                for runtime in everything
                if runtime.record.parent_runtime_id in owned
                or runtime.record.created_by_runtime_id in owned
            }
            if grown <= owned:
                break
            owned |= grown
        return tuple(
            runtime for runtime in everything if runtime.runtime_id in owned
        )

    def protected_runtime_ids(self) -> set[str]:
        """Return live and currently-creating IDs that retention must preserve."""

        with self._lock:
            return set(self._objects) | set(self._creating)

    def protected_artifact_paths(self) -> set[Path]:
        """Return artifact directories belonging to active operation workers."""

        with self._lock:
            runtimes = tuple(self._objects.values())
        return {
            path.resolve()
            for runtime in runtimes
            for path in runtime.active_artifact_dirs()
        }

    def list_states(self) -> tuple[RuntimeSnapshot | RuntimeRecord, ...]:
        """Return every runtime this registry knows, live snapshots over records.

        Unlike `list_session_states`, this includes the orchestrator-owned shared
        runtimes, which no session scopes. Ended runtimes stay listed until retention
        deletes their records.
        """

        states: dict[str, RuntimeSnapshot | RuntimeRecord] = {
            record.runtime_id: record for record in self._repository.list_all()
        }
        with self._lock:
            runtimes = tuple(self._objects.values())
        for runtime in runtimes:
            states[runtime.runtime_id] = runtime.check_status()
        return tuple(
            sorted(
                states.values(),
                key=lambda state: (state.created_at, state.runtime_id),
            )
        )

    def list_session_states(
        self,
        session_id: str,
    ) -> tuple[RuntimeSnapshot | RuntimeRecord, ...]:
        """Return durable runtime history with live snapshots overriding records."""

        states: dict[str, RuntimeSnapshot | RuntimeRecord] = {
            record.runtime_id: record
            for record in self._repository.list_by_session(session_id)
        }
        for runtime in self.list_session(session_id):
            states[runtime.runtime_id] = runtime.check_status()
        return tuple(
            sorted(
                states.values(),
                key=lambda state: (state.created_at, state.runtime_id),
            )
        )

    def subscribe(
        self,
        callback: Callable[[RuntimeSnapshot], None],
    ) -> Callable[[], None]:
        """Observe live lifecycle snapshots until the returned remover is called."""

        with self._lock:
            if self._closed:
                raise RuntimeError("Runtime registry is shut down.")
            self._subscribers.append(callback)

        def remove() -> None:
            with self._lock:
                try:
                    self._subscribers.remove(callback)
                except ValueError:
                    pass

        return remove

    def _notify_subscribers(self, snapshot: RuntimeSnapshot) -> None:
        """Hand one immutable update to the notifier thread and return immediately.

        Lifecycle updates are produced while a runtime holds its own lock, and
        subscribers take locks of their own — the orchestrator's, to read watches.
        Calling them inline therefore inverts lock order against any thread that
        takes the orchestrator lock before touching a runtime, and deadlocks.

        These updates are observational, so delivering them slightly later costs
        nothing and removes the inversion entirely: no runtime ever blocks on
        observer code.
        """

        with self._lock:
            if self._closed:
                return
            self._ensure_notifier()
            self._updates.put(snapshot)

    def _ensure_notifier(self) -> None:
        """Start the single notifier thread on first use."""

        with self._lock:
            if self._closed:
                return
            if self._notifier is not None and self._notifier.is_alive():
                return
            self._notifier = threading.Thread(
                target=self._drain_updates,
                name="aiix-runtime-updates",
                daemon=True,
            )
            self._notifier.start()

    def _drain_updates(self) -> None:
        """Deliver queued lifecycle updates to subscribers off the producer thread."""

        while True:
            snapshot = self._updates.get()
            if snapshot is None:
                return
            with self._lock:
                subscribers = tuple(self._subscribers)
            for callback in subscribers:
                try:
                    callback(snapshot)
                except Exception:  # noqa: BLE001
                    pass

    def stop_session(self, session_id: str, reason: str = "session stopped") -> None:
        """Cancel and join every runtime the session owns, directly or transitively."""

        runtimes = self.list_session_tree(session_id)
        for runtime in runtimes:
            runtime.request_cancel(reason)
        for runtime in runtimes:
            runtime.wait(timeout=5.0)
        for runtime in runtimes:
            self.remove_terminal(runtime.runtime_id)

    def cancel_runtime(
        self,
        runtime_id: str,
        reason: str = "runtime cancelled",
        *,
        terminate: bool = True,
    ) -> bool:
        """Cancel one runtime, its child runtimes, and sourced operations."""

        runtime = self.get(runtime_id)
        if runtime is None:
            return False
        with self._lock:
            runtimes = tuple(self._objects.values())
        for candidate in runtimes:
            if candidate.runtime_id != runtime_id:
                candidate.cancel_source(runtime_id, reason)
        child_ids = [
            candidate.runtime_id
            for candidate in runtimes
            if candidate.record.parent_runtime_id == runtime_id
        ]
        for child_id in child_ids:
            self.cancel_runtime(child_id, reason, terminate=True)
        if terminate:
            runtime.request_cancel(reason)
        else:
            runtime.cancel_all_operations(reason)
        return True

    def stop_all(self, reason: str = "orchestrator stopped") -> None:
        """Stop every runtime and release the registry's in-memory ownership."""

        with self._lock:
            self._closed = True
            runtimes = tuple(self._objects.values())
        for runtime in runtimes:
            runtime.request_cancel(reason)
        for runtime in runtimes:
            runtime.wait(timeout=5.0)
        with self._lock:
            # Shutdown is terminal for this registry. Every wrapper has received
            # cancellation and had a bounded join opportunity; retain its durable
            # lifecycle record, but never retain the live Python object graph.
            self._objects.clear()
            self._creating.clear()
        self._stop_notifier()

    def _stop_notifier(self) -> None:
        """Stop lifecycle delivery and release callbacks and queued snapshots."""

        with self._lock:
            notifier = self._notifier
            self._notifier = None
            self._subscribers.clear()
        if notifier is not None and notifier.is_alive():
            self._updates.put(None)
            if notifier is not threading.current_thread():
                notifier.join(timeout=5.0)
            if notifier.is_alive():
                # The sentinel must remain queued if a subscriber callback is still
                # unwinding; consuming it here would strand the notifier forever.
                return
        while True:
            try:
                self._updates.get_nowait()
            except queue.Empty:
                break

    def remove_terminal(self, runtime_id: str) -> bool:
        """Remove a terminal live wrapper while retaining its stored record."""

        with self._lock:
            runtime = self._objects.get(runtime_id)
            if runtime is None:
                return False
            if runtime.check_status().status not in RUNTIME_TERMINAL_STATUSES:
                return False
            self._objects.pop(runtime_id, None)
            return True
