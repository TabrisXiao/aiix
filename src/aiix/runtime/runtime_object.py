"""Reusable lifecycle, supervision, and dependency shell for runtime modules."""

from __future__ import annotations

import os
import json
import re
import threading
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Protocol

from aiix.domain.models import RUNTIME_TERMINAL_STATUSES, RuntimeRecord
from aiix.domain.protocol import utc_now_iso
from aiix.runtime.cancellation import CancellationToken
from aiix.runtime.runtime_request import RuntimeRequestController
from aiix.runtime.runtime_retention import RuntimeArtifactGuard
from aiix.runtime.runtime_scheduler import (
    RuntimeAdmission,
    RuntimeLease,
    RuntimeMailboxFullError,
    RuntimeResourceClaim,
    RuntimeScheduler,
)
from aiix.storage.base import RuntimeRepository


class RuntimeLostError(RuntimeError):
    """Tell the wrapper that supervised external execution was irrecoverably lost."""


@dataclass(slots=True, frozen=True)
class RuntimeOperationKey:
    """Identify one transient operation inside a persistent runtime."""

    source_runtime_id: str
    signature: str

    def display(self) -> str:
        """Return the stable human-readable operation key."""

        return f"{self.source_runtime_id}:{self.signature}"


@dataclass(slots=True, frozen=True)
class RuntimeInstruction:
    """Carry one instruction accepted while a runtime is active.

    `source` is who sent it, stamped by `Port` from the identity it was bound to at
    hand-out time. It is not taken from the package: a sender that could write its own
    name into the payload could write someone else's.
    """

    signature: str
    payload: Any
    source: str = ""


@dataclass(slots=True, frozen=True)
class RuntimeSnapshot:
    """Expose an immediate thread-safe view of a runtime object."""

    runtime_id: str
    runtime_kind: str
    session_id: str
    parent_runtime_id: str | None
    signature: str | None
    status: str
    created_at: str
    updated_at: str
    worker_alive: bool
    active_operations: int
    pending_instructions: int
    pending_requests: int
    end_reason: str | None = None


class RuntimeModule(Protocol):
    """Implement domain work executed inside a `RuntimeObject`."""

    def run(self, context: "RuntimeOperationContext", payload: Any) -> Any:
        """Execute one operation and return its transient response payload."""

    def cancel(
        self,
        context: "RuntimeOperationContext",
        reason: str,
    ) -> None:
        """Optionally interrupt module-specific resources."""


class RuntimeOperationContext:
    """Give a wrapped module controlled access to runtime services.

    The wrapper manufactures this; a module never builds its own. That is what makes
    `conduit` trustworthy as routing identity: a module reaches other runtimes through
    the conduit it is handed, and has nothing to name but the capability it wants.
    """

    def __init__(
        self,
        runtime_id: str,
        key: RuntimeOperationKey,
        cancellation: CancellationToken,
        artifact_dir: Path,
        drain_instructions: Callable[[], tuple[RuntimeInstruction, ...]],
        requests: RuntimeRequestController,
        conduit: Any = None,
    ) -> None:
        """Store operation-scoped control primitives."""

        self.runtime_id = runtime_id
        self.key = key
        self.cancellation = cancellation
        self.artifact_dir = artifact_dir
        self.requests = requests
        # Typed `Any` on purpose: `ports` imports this module, so naming
        # `RuntimeConduit` here would close an import cycle.
        self.conduit = conduit
        self._drain_instructions = drain_instructions

    def is_cancelled(self) -> bool:
        """Return whether cancellation was requested for this operation."""

        return self.cancellation.is_cancelled()

    def drain_instructions(self) -> tuple[RuntimeInstruction, ...]:
        """Return and remove instructions queued for the wrapped runtime."""

        return self._drain_instructions()


@dataclass(slots=True)
class _RuntimeOperation:
    """Hold one wrapper-owned worker and its control state."""

    key: RuntimeOperationKey
    context: RuntimeOperationContext
    thread: threading.Thread
    lease: RuntimeLease | None = None


class RuntimeObject:
    """Wrap a domain module with lifecycle and worker supervision.

    The orchestrator owns this object, but the object owns its workers,
    cancellation tokens, instruction queue, and aggregate lifecycle status.
    Results remain transient and are handed to callbacks; `RuntimeRecord` stores
    lifecycle only.
    """

    # The status that implies a live worker should exist. `idle` is alive but has none.
    _ACTIVE_STATUSES = {"active"}
    _TERMINAL_STATUSES = RUNTIME_TERMINAL_STATUSES

    def __init__(
        self,
        record: RuntimeRecord,
        module: RuntimeModule,
        repository: RuntimeRepository,
        artifact_root_for_session: Callable[[str | None], Path],
        *,
        max_operations: int = 1,
        max_instructions: int = 32,
        max_requests: int = 64,
        persistent: bool = True,
        scheduler: RuntimeScheduler | None = None,
        runtime_lease: RuntimeLease | None = None,
        artifact_guard: RuntimeArtifactGuard | None = None,
        on_update: Callable[[RuntimeSnapshot], None] | None = None,
        conduit: Any = None,
    ) -> None:
        """Register a persistent or one-shot wrapper around one module."""

        if max_operations < 1:
            raise ValueError("max_operations must be at least 1.")
        if max_instructions < 1:
            raise ValueError("max_instructions must be at least 1.")
        if max_requests < 1:
            raise ValueError("max_requests must be at least 1.")
        self.record = record
        self.module = module
        # This runtime's own conduit, bound to its identity by whoever created it.
        # Every operation gets it; nothing else routes on this runtime's behalf.
        self.conduit = conduit
        self._repository = repository
        self._artifact_root_for_session = artifact_root_for_session
        self._max_operations = max_operations
        self._max_instructions = max_instructions
        self._persistent = persistent
        self._scheduler = scheduler
        self._runtime_lease = runtime_lease
        self._artifact_guard = artifact_guard or RuntimeArtifactGuard()
        # Initial persistence happens before the registry publishes this object;
        # attach observers only after that constructor transition is complete.
        self._on_update: Callable[[RuntimeSnapshot], None] | None = None
        self._lock = threading.RLock()
        self._instructions: deque[RuntimeInstruction] = deque()
        self._operations: dict[RuntimeOperationKey, _RuntimeOperation] = {}
        self.requests = RuntimeRequestController(max_requests)
        self._on_inbox_pending: Callable[[str], None] | None = None
        self._closed = False
        self._detaching = False
        self._module_closed = False
        # A rehydrated host reuses its stored record; the previous life's end reason
        # does not describe this one.
        self.record.end_reason = None
        self._transition("idle")
        self._on_update = on_update

    @property
    def runtime_id(self) -> str:
        """Return this runtime's stable routing identity."""

        return self.record.runtime_id

    def check_status(self) -> RuntimeSnapshot:
        """Return lifecycle and worker liveness without waiting for module code."""

        with self._lock:
            workers = tuple(operation.thread for operation in self._operations.values())
            alive = any(worker.is_alive() for worker in workers)
            if self.record.status in self._ACTIVE_STATUSES and not alive:
                # A normal worker removes itself and returns the persistent wrapper
                # to idle before exiting. Reaching this branch means wrapper state
                # and worker liveness diverged unexpectedly: the runtime still exists
                # but can no longer be trusted with work until it is stopped.
                self._transition_locked("error")
            return self._snapshot_locked(worker_alive=alive)

    def active_operation_keys(self) -> tuple[RuntimeOperationKey, ...]:
        """Return immutable identities for currently supervised operations."""

        with self._lock:
            return tuple(self._operations)

    def active_artifact_dirs(self) -> tuple[Path, ...]:
        """Return operation directories that retention must not remove."""

        with self._lock:
            return tuple(
                operation.context.artifact_dir
                for operation in self._operations.values()
            )

    def start_operation(
        self,
        key: RuntimeOperationKey,
        payload: Any,
        *,
        on_result: Callable[[Any], None],
        on_error: Callable[[BaseException], None],
        thread_name: str | None = None,
        before_start: Callable[[], None] | None = None,
        resource_claims: tuple[RuntimeResourceClaim, ...] = (),
        admission_timeout: float | None = 0.0,
        session_id: str | None = None,
    ) -> RuntimeAdmission:
        """Start one module operation after local and scheduler admission.

        `session_id` is the session this *operation* belongs to, for the scheduler's
        per-session accounting. It defaults to the runtime's own, which is right for a
        runtime a session owns — but `D7` makes a session scope agent runtimes only, so
        a runtime shared across sessions has none of its own and must be told whose
        work it is about to run. Without that, every session's operations would share
        one bucket and `max_active_operations_per_session` would silently become a
        global cap, letting one busy session starve the rest.
        """

        with self._lock:
            if self._closed or self.record.status in self._TERMINAL_STATUSES:
                return RuntimeAdmission.rejected(
                    "runtime_closed",
                    f"Runtime is closed: {self.runtime_id}",
                )
            if self.record.status == "error":
                return RuntimeAdmission.rejected(
                    "runtime_error",
                    f"Runtime is in error: {self.runtime_id}",
                )
            if key in self._operations:
                return RuntimeAdmission.rejected(
                    "duplicate_operation",
                    f"Runtime operation is already active: {key.display()}",
                )
            if len(self._operations) >= self._max_operations:
                return RuntimeAdmission.rejected(
                    "runtime_operation_limit",
                    f"Runtime operation limit reached: {self.runtime_id}",
                    retryable=True,
                )

        operation_session_id = (
            session_id if session_id is not None else self.record.session_id
        )
        lease: RuntimeLease | None = None
        if self._scheduler is not None:
            admission, lease = self._scheduler.acquire_operation(
                operation_session_id,
                resource_claims,
                timeout=admission_timeout,
            )
            if not admission:
                return admission
        else:
            admission = RuntimeAdmission.admitted()

        try:
            return self._start_admitted_operation(
                key,
                payload,
                on_result=on_result,
                on_error=on_error,
                thread_name=thread_name,
                before_start=before_start,
                lease=lease,
                admission=admission,
                operation_session_id=operation_session_id,
            )
        except BaseException:
            if lease is not None:
                lease.release()
            raise

    def _start_admitted_operation(
        self,
        key: RuntimeOperationKey,
        payload: Any,
        *,
        on_result: Callable[[Any], None],
        on_error: Callable[[BaseException], None],
        thread_name: str | None,
        before_start: Callable[[], None] | None,
        lease: RuntimeLease | None,
        admission: RuntimeAdmission,
        operation_session_id: str | None,
    ) -> RuntimeAdmission:
        """Publish and start an operation whose scheduler lease is held."""

        with self._lock:
            if self._closed or self.record.status in self._TERMINAL_STATUSES:
                if lease is not None:
                    lease.release()
                return RuntimeAdmission.rejected(
                    "runtime_closed",
                    f"Runtime is closed: {self.runtime_id}",
                )
            if self.record.status == "error":
                if lease is not None:
                    lease.release()
                return RuntimeAdmission.rejected(
                    "runtime_error",
                    f"Runtime is in error: {self.runtime_id}",
                )
            if key in self._operations:
                if lease is not None:
                    lease.release()
                return RuntimeAdmission.rejected(
                    "duplicate_operation",
                    f"Runtime operation is already active: {key.display()}",
                )
            if len(self._operations) >= self._max_operations:
                if lease is not None:
                    lease.release()
                return RuntimeAdmission.rejected(
                    "runtime_operation_limit",
                    f"Runtime operation limit reached: {self.runtime_id}",
                    retryable=True,
                )
            cancellation = CancellationToken()
            artifact_dir = self._artifact_dir(key, operation_session_id)
            self._artifact_guard.activate(artifact_dir)
            try:
                artifact_dir.mkdir(parents=True, exist_ok=True)
                self._write_artifact_manifest(
                    artifact_dir,
                    {
                        "schema_version": 1,
                        "kind": "runtime_operation",
                        "artifact_id": artifact_dir.name,
                        "session_id": operation_session_id,
                        "runtime_id": self.record.runtime_id,
                        "source_runtime_id": key.source_runtime_id,
                        "signature": key.signature,
                        "status": "active",
                    },
                )
                context = RuntimeOperationContext(
                    runtime_id=self.record.runtime_id,
                    key=key,
                    cancellation=cancellation,
                    artifact_dir=artifact_dir,
                    drain_instructions=self.drain_instructions,
                    requests=self.requests,
                    conduit=self.conduit,
                )
                worker = threading.Thread(
                    target=self._run_operation,
                    args=(key, context, payload, on_result, on_error),
                    name=thread_name or f"aiix-{self.record.runtime_kind}-{key.signature}",
                    daemon=True,
                )
            except BaseException:
                self._finish_artifact(artifact_dir)
                self._artifact_guard.deactivate(artifact_dir)
                raise
            self._operations[key] = _RuntimeOperation(
                key=key,
                context=context,
                thread=worker,
                lease=lease,
            )
            self._transition_locked("active")
            if before_start is not None:
                try:
                    before_start()
                except Exception:
                    self._operations.pop(key, None)
                    self._finish_artifact(artifact_dir)
                    self._artifact_guard.deactivate(artifact_dir)
                    self._transition_locked("idle")
                    raise
            try:
                worker.start()
            except BaseException:
                self._operations.pop(key, None)
                self._finish_artifact(artifact_dir)
                self._artifact_guard.deactivate(artifact_dir)
                self._transition_locked("idle")
                raise
            return admission

    def queue_instruction(
        self,
        instruction: RuntimeInstruction,
        *,
        on_queued: Callable[[], None] | None = None,
        notify: bool = True,
    ) -> None:
        """Accept an instruction into the runtime-level inbox, idle or busy.

        Admission does not depend on a runtime being busy. Rejection is reserved for
        capacity and lifecycle, never for busyness.

        Every accepted package reports that the inbox has work, because what to do
        about it is the receiver's policy, not this wrapper's: a single-operation agent
        wakes only when idle, while a runtime that serves many operations at once may
        start another immediately. Pass `notify=False` when returning a package that
        could not be started — re-announcing it would spin.
        """

        wake = False
        with self._lock:
            if self._closed or self.record.status in self._TERMINAL_STATUSES:
                raise RuntimeError(f"Runtime is closed: {self.runtime_id}")
            if self.record.status == "error":
                raise RuntimeError(f"Runtime is in error: {self.runtime_id}")
            if len(self._instructions) >= self._max_instructions:
                raise RuntimeMailboxFullError("instruction", self._max_instructions)
            self._instructions.append(instruction)
            self._touch_locked()
            # A worker at a safe checkpoint cannot apply this instruction until
            # its originating request's handshake has been emitted.
            if on_queued is not None:
                try:
                    on_queued()
                except Exception:
                    self._instructions.pop()
                    self._touch_locked()
                    raise
            wake = notify
        if wake:
            self._notify_inbox_pending()

    def set_inbox_pending_handler(
        self,
        handler: Callable[[str], None] | None,
    ) -> None:
        """Bind the callback that wakes this runtime when its inbox needs draining."""

        with self._lock:
            self._on_inbox_pending = handler

    def _notify_inbox_pending(self) -> None:
        """Report that queued inbox work exists with no worker to apply it.

        Always called outside the wrapper lock: the handler starts an operation,
        which takes the lock again.
        """

        handler = self._on_inbox_pending
        if handler is None:
            return
        try:
            handler(self.runtime_id)
        except Exception:  # noqa: BLE001
            # Waking is best-effort. A failure must not damage the runtime that was
            # merely reporting queued work; the inbox stays queued for the next turn.
            pass

    def drain_instructions(
        self,
        max_items: int | None = None,
    ) -> tuple[RuntimeInstruction, ...]:
        """Drain up to ``max_items`` queued instructions in arrival order.

        A bounded drain lets capacity-managed runtimes take one admitted package at
        a time. If starting that package is temporarily refused, later packages stay
        in the mailbox instead of being removed before they can be preserved.
        """

        if max_items is not None and max_items < 1:
            raise ValueError("max_items must be at least 1.")

        with self._lock:
            count = (
                len(self._instructions)
                if max_items is None
                else min(max_items, len(self._instructions))
            )
            instructions = tuple(self._instructions.popleft() for _ in range(count))
            if instructions:
                self._touch_locked()
            return instructions

    def cancel_operation(self, key: RuntimeOperationKey, reason: str = "cancelled") -> bool:
        """Cancel one operation and invoke the module-specific cancellation hook."""

        with self._lock:
            operation = self._operations.get(key)
            if operation is None:
                return False
            operation.context.cancellation.cancel()
            self._call_cancel_hook(operation.context, reason)
            self._touch_locked()
            return True

    def cancel_source(self, source_runtime_id: str, reason: str = "cancelled") -> int:
        """Cancel every active operation requested by one source runtime."""

        with self._lock:
            keys = [
                key
                for key in self._operations
                if key.source_runtime_id == source_runtime_id
            ]
        return sum(self.cancel_operation(key, reason) for key in keys)

    def cancel_all_operations(self, reason: str = "cancelled") -> int:
        """Cancel active operations without terminating the persistent runtime."""

        with self._lock:
            keys = list(self._operations)
        return sum(self.cancel_operation(key, reason) for key in keys)

    def request_cancel(self, reason: str = "runtime stopped") -> None:
        """Cancel all work and move this persistent runtime toward termination."""

        with self._lock:
            if self._closed or self.record.status in self._TERMINAL_STATUSES:
                return
            self._closed = True
            # Recorded now, applied when the runtime reaches `lost`: the orchestrator
            # asked for this end, whatever the unwinding work reports. Work still
            # unwinding keeps the runtime `active` until its last worker retires.
            self.record.end_reason = "terminated"
            self._touch_locked()
            operations = tuple(self._operations.values())
            self.requests.cancel_all()
        for operation in operations:
            operation.context.cancellation.cancel()
            self._call_cancel_hook(operation.context, reason)
        if not operations:
            with self._lock:
                self._transition_locked("lost")
            self._close_module(reason)

    def detach(self, reason: str = "runtime detached") -> None:
        """Stop supervising external work without cancelling that work.

        Only modules with an explicit ``detach`` hook may use this path. It is
        intended for supervisor-backed detached jobs during clean AIIX shutdown.
        The durable record remains nonterminal so the next process can reconcile
        and reattach it.
        """

        detach = getattr(self.module, "detach", None)
        if not callable(detach):
            raise RuntimeError(f"Runtime does not support detach: {self.runtime_id}")
        with self._lock:
            if self._closed or self.record.status in self._TERMINAL_STATUSES:
                return
            self._closed = True
            self._detaching = True
            operations = tuple(self._operations.values())
            self.requests.cancel_all()
            self._touch_locked()
        for operation in operations:
            try:
                detach(operation.context, reason)
            except Exception:  # noqa: BLE001
                pass
        if not operations:
            self._close_module(reason)

    def wait(self, timeout: float | None = None) -> bool:
        """Wait for currently active workers; return whether all have stopped."""

        with self._lock:
            workers = tuple(operation.thread for operation in self._operations.values())
        for worker in workers:
            if worker is threading.current_thread():
                continue
            worker.join(timeout=timeout)
        with self._lock:
            return not any(
                operation.thread.is_alive() for operation in self._operations.values()
            )

    def _run_operation(
        self,
        key: RuntimeOperationKey,
        context: RuntimeOperationContext,
        payload: Any,
        on_result: Callable[[Any], None],
        on_error: Callable[[BaseException], None],
    ) -> None:
        """Execute and supervise one operation worker."""

        try:
            result = self.module.run(context, payload)
            with self._lock:
                if not self._persistent and not self._detaching:
                    # A one-shot runtime that returns has `finished` however its work
                    # went; success or failure travels in the request's final response.
                    self._end_locked("finished")
            if not self._detaching:
                on_result(result)
        except BaseException as exc:  # noqa: BLE001
            with self._lock:
                if not self._persistent and not self._detaching:
                    self._end_locked("finished")
            try:
                if not self._detaching:
                    on_error(exc)
            except Exception:  # noqa: BLE001
                pass
        finally:
            self._finish_artifact(context.artifact_dir)
            try:
                os.utime(context.artifact_dir, None)
            except OSError:
                pass
            self._artifact_guard.deactivate(context.artifact_dir)
            close_module = False
            transitioned = False
            wake = False
            operation_lease: RuntimeLease | None = None
            with self._lock:
                operation = self._operations.pop(key, None)
                operation_lease = operation.lease if operation is not None else None
                if self._detaching:
                    close_module = not self._operations
                elif self._closed:
                    if not self._operations:
                        if self.record.status not in self._TERMINAL_STATUSES:
                            self._end_locked("terminated")
                            transitioned = True
                        close_module = True
                elif not self._persistent and not self._operations:
                    if self.record.status not in self._TERMINAL_STATUSES:
                        self._end_locked("finished")
                        transitioned = True
                    close_module = True
                elif not self._operations:
                    self._transition_locked("idle")
                    transitioned = True
                else:
                    self._transition_locked("active")
                    transitioned = True
                # Retiring an operation frees capacity, so anything still queued gets
                # announced again. Deciding this under the same lock that retires the
                # operation is what closes the handoff race: a package queued at any
                # point either finds a live worker, or is seen here.
                wake = bool(self._instructions)
                if not transitioned:
                    self._notify_update_locked()
            if operation_lease is not None:
                operation_lease.release()
            if close_module:
                self._close_module("runtime stopped")
            if wake:
                self._notify_inbox_pending()

    def _call_cancel_hook(
        self,
        context: RuntimeOperationContext,
        reason: str,
    ) -> None:
        """Invoke optional module cleanup without weakening cancellation."""

        cancel = getattr(self.module, "cancel", None)
        if not callable(cancel):
            return
        try:
            cancel(context, reason)
        except Exception:  # noqa: BLE001
            pass

    def _close_module(self, reason: str) -> None:
        """Close module-owned resources exactly once after workers terminate."""

        with self._lock:
            if self._module_closed:
                return
            self._module_closed = True
        close = getattr(self.module, "close", None)
        if not callable(close):
            return
        try:
            close(reason)
        except Exception:  # noqa: BLE001
            pass

    def _end_locked(self, end_reason: str) -> None:
        """Move to `lost`, keeping an end reason the orchestrator already recorded.

        A cancel requested before a one-shot runtime returns stays `terminated`: the
        orchestrator asked for that end first.
        """

        if self.record.end_reason is None:
            self.record.end_reason = end_reason
        self._transition_locked("lost")

    def _transition(self, status: str) -> None:
        """Persist one lifecycle transition."""

        with self._lock:
            self._transition_locked(status)

    def _transition_locked(self, status: str) -> None:
        """Persist a lifecycle transition while holding the wrapper lock."""

        self.record.status = status
        self.record.updated_at = utc_now_iso()
        self._repository.save(self.record)
        self._notify_update_locked()
        if status in self._TERMINAL_STATUSES and self._runtime_lease is not None:
            self._runtime_lease.release()

    def release_ownership(self) -> None:
        """Release registry admission when a nonterminal runtime is detached."""

        if self._runtime_lease is not None:
            self._runtime_lease.release()

    def _touch_locked(self) -> None:
        """Persist an update timestamp without changing lifecycle status."""

        self.record.updated_at = utc_now_iso()
        self._repository.save(self.record)
        self._notify_update_locked()

    def _snapshot_locked(self, *, worker_alive: bool | None = None) -> RuntimeSnapshot:
        """Build a snapshot without performing liveness reconciliation."""

        workers = tuple(operation.thread for operation in self._operations.values())
        alive = (
            any(worker.is_alive() for worker in workers)
            if worker_alive is None
            else worker_alive
        )
        return RuntimeSnapshot(
            runtime_id=self.record.runtime_id,
            runtime_kind=self.record.runtime_kind,
            session_id=self.record.session_id,
            parent_runtime_id=self.record.parent_runtime_id,
            signature=self.record.signature,
            status=self.record.status,
            created_at=self.record.created_at,
            updated_at=self.record.updated_at,
            worker_alive=alive,
            active_operations=len(self._operations),
            pending_instructions=len(self._instructions),
            pending_requests=self.requests.pending_count(),
            end_reason=self.record.end_reason,
        )

    def _notify_update_locked(self) -> None:
        """Publish a best-effort immutable lifecycle snapshot to the registry."""

        if self._on_update is None:
            return
        try:
            self._on_update(self._snapshot_locked())
        except Exception:  # noqa: BLE001
            # Observability must never be able to fail runtime execution.
            pass

    def _artifact_dir(
        self,
        key: RuntimeOperationKey,
        session_id: str | None,
    ) -> Path:
        """Return one flat, session-owned temporary operation directory."""

        root = self._artifact_root_for_session(session_id).resolve()
        artifact_id = "op_{}_{}".format(
            _safe_path_component(key.source_runtime_id),
            _safe_path_component(key.signature),
        )
        path = (root / artifact_id).resolve()
        if path.parent != root:
            raise ValueError("Runtime operation artifact escapes its temp root.")
        return path

    @staticmethod
    def _write_artifact_manifest(path: Path, payload: dict[str, object]) -> None:
        """Atomically publish one common temporary-artifact manifest."""

        from aiix.domain.protocol import utc_now_iso

        manifest = dict(payload)
        timestamp = utc_now_iso()
        manifest.setdefault("created_at", timestamp)
        manifest["updated_at"] = timestamp
        target = path / "manifest.json"
        temporary = path / f".manifest.{os.getpid()}.{threading.get_ident()}.tmp"
        with temporary.open("w", encoding="utf-8", newline="\n") as handle:
            json.dump(manifest, handle, ensure_ascii=True, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, target)

    @classmethod
    def _finish_artifact(cls, path: Path) -> None:
        """Mark an operation artifact inactive without encoding work outcome."""

        manifest_path = path / "manifest.json"
        try:
            payload = json.loads(manifest_path.read_text(encoding="utf-8"))
            if not isinstance(payload, dict):
                return
            payload["status"] = "inactive"
            cls._write_artifact_manifest(path, payload)
        except (OSError, json.JSONDecodeError):
            return


def _safe_path_component(value: str) -> str:
    """Convert an opaque identifier into one safe path component."""

    normalized = re.sub(r"[^A-Za-z0-9_.-]+", "_", value).strip("._")
    return normalized or "unknown"
