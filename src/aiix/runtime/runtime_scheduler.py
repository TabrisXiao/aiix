"""Bounded resource admission for runtime objects and their operations."""

from __future__ import annotations

import threading
import time
from collections import Counter
from dataclasses import dataclass


@dataclass(slots=True, frozen=True)
class RuntimeSchedulerLimits:
    """Configure process-wide runtime and operation capacity."""

    max_active_runtimes: int = 256
    max_active_runtimes_per_session: int = 32
    max_child_runtimes_per_parent: int = 8
    max_active_operations: int = 64
    max_active_operations_per_session: int = 16
    max_shell_execution_operations_per_session: int = 8
    max_internet_operations_per_session: int = 4
    max_internet_operations_per_origin: int = 2
    max_tool_operations: int = 4
    max_provider_operations: int = 8
    max_active_shell_jobs: int = 64
    max_active_shell_jobs_per_session: int = 8
    max_waiters: int = 64
    admission_timeout_seconds: float = 0.0
    max_instructions_per_runtime: int = 32
    max_requests_per_runtime: int = 64

    @classmethod
    def from_dict(cls, values: dict[str, object] | None) -> "RuntimeSchedulerLimits":
        """Load positive limits while retaining safe defaults for bad values."""

        defaults = cls()
        raw = values or {}

        def positive_int(name: str) -> int:
            fallback = int(getattr(defaults, name))
            try:
                value = int(raw.get(name, fallback))
            except (TypeError, ValueError):
                return fallback
            return value if value > 0 else fallback

        try:
            timeout = float(
                raw.get("admission_timeout_seconds", defaults.admission_timeout_seconds)
            )
        except (TypeError, ValueError):
            timeout = defaults.admission_timeout_seconds
        return cls(
            max_active_runtimes=positive_int("max_active_runtimes"),
            max_active_runtimes_per_session=positive_int(
                "max_active_runtimes_per_session"
            ),
            max_child_runtimes_per_parent=positive_int(
                "max_child_runtimes_per_parent"
            ),
            max_active_operations=positive_int("max_active_operations"),
            max_active_operations_per_session=positive_int(
                "max_active_operations_per_session"
            ),
            max_shell_execution_operations_per_session=positive_int(
                "max_shell_execution_operations_per_session"
            ),
            max_internet_operations_per_session=positive_int(
                "max_internet_operations_per_session"
            ),
            max_internet_operations_per_origin=positive_int(
                "max_internet_operations_per_origin"
            ),
            max_tool_operations=positive_int("max_tool_operations"),
            max_provider_operations=positive_int("max_provider_operations"),
            max_active_shell_jobs=positive_int("max_active_shell_jobs"),
            max_active_shell_jobs_per_session=positive_int(
                "max_active_shell_jobs_per_session"
            ),
            max_waiters=positive_int("max_waiters"),
            admission_timeout_seconds=max(0.0, timeout),
            max_instructions_per_runtime=positive_int(
                "max_instructions_per_runtime"
            ),
            max_requests_per_runtime=positive_int("max_requests_per_runtime"),
        )


@dataclass(slots=True, frozen=True)
class RuntimeResourceClaim:
    """Name one infrastructure resource consumed by an operation."""

    category: str
    key: str


@dataclass(slots=True, frozen=True)
class RuntimeAdmission:
    """Return an explicit admission decision without creating hidden work."""

    accepted: bool
    code: str
    message: str
    retryable: bool = False

    def __bool__(self) -> bool:
        """Keep existing truth-value call sites concise."""

        return self.accepted

    @classmethod
    def admitted(cls) -> "RuntimeAdmission":
        """Build the common successful decision."""

        return cls(True, "admitted", "Runtime work admitted.")

    @classmethod
    def rejected(
        cls,
        code: str,
        message: str,
        *,
        retryable: bool = False,
    ) -> "RuntimeAdmission":
        """Build one typed rejection."""

        return cls(False, code, message, retryable)


class RuntimeAdmissionError(RuntimeError):
    """Raise a typed scheduler decision from create-style APIs."""

    def __init__(self, admission: RuntimeAdmission) -> None:
        super().__init__(admission.message)
        self.admission = admission


class RuntimeMailboxFullError(RuntimeError):
    """Report a bounded runtime mailbox refusing additional entries."""

    def __init__(self, mailbox: str, limit: int) -> None:
        super().__init__(f"Runtime {mailbox} mailbox is full (limit {limit}).")
        self.mailbox = mailbox
        self.limit = limit


@dataclass(slots=True, frozen=True)
class RuntimeSchedulerSnapshot:
    """Expose scheduler counters without leaking mutable internals."""

    active_runtimes: int
    active_operations: int
    waiting_admissions: int
    session_runtimes: dict[str, int]
    session_operations: dict[str, int]
    resource_operations: dict[str, int]
    active_shell_jobs: int
    session_shell_jobs: dict[str, int]


class RuntimeLease:
    """Release one admitted resource allocation exactly once."""

    def __init__(self, release) -> None:
        self._release = release
        self._lock = threading.Lock()
        self._released = False

    def release(self) -> None:
        """Return capacity to the scheduler idempotently."""

        with self._lock:
            if self._released:
                return
            self._released = True
        self._release()


class RuntimeScheduler:
    """Issue bounded leases without interpreting runtime payloads or dependencies."""

    def __init__(self, limits: RuntimeSchedulerLimits | None = None) -> None:
        self.limits = limits or RuntimeSchedulerLimits()
        self._condition = threading.Condition(threading.RLock())
        self._runtime_ids: set[str] = set()
        self._session_runtimes: Counter[str] = Counter()
        self._parent_children: Counter[str] = Counter()
        self._active_operations = 0
        self._session_operations: Counter[str] = Counter()
        self._resource_operations: Counter[tuple[str, str]] = Counter()
        self._shell_job_signatures: set[str] = set()
        self._session_shell_jobs: Counter[str] = Counter()
        self._waiting_admissions = 0

    def acquire_runtime(
        self,
        runtime_id: str,
        session_id: str,
        parent_runtime_id: str | None,
        *,
        timeout: float | None = 0.0,
    ) -> tuple[RuntimeAdmission, RuntimeLease | None]:
        """Admit one live wrapper before any durable record is created."""

        def blocked() -> RuntimeAdmission | None:
            if runtime_id in self._runtime_ids:
                return RuntimeAdmission.rejected(
                    "duplicate_runtime", f"Runtime is already active: {runtime_id}"
                )
            if len(self._runtime_ids) >= self.limits.max_active_runtimes:
                return RuntimeAdmission.rejected(
                    "global_runtime_limit",
                    "Global active-runtime limit reached.",
                    retryable=True,
                )
            if (
                self._session_runtimes[session_id]
                >= self.limits.max_active_runtimes_per_session
            ):
                return RuntimeAdmission.rejected(
                    "session_runtime_limit",
                    f"Session active-runtime limit reached: {session_id}",
                    retryable=True,
                )
            if (
                parent_runtime_id
                and self._parent_children[parent_runtime_id]
                >= self.limits.max_child_runtimes_per_parent
            ):
                return RuntimeAdmission.rejected(
                    "parent_child_runtime_limit",
                    f"Child-runtime limit reached for parent: {parent_runtime_id}",
                    retryable=True,
                )
            return None

        def reserve() -> None:
            self._runtime_ids.add(runtime_id)
            self._session_runtimes[session_id] += 1
            if parent_runtime_id:
                self._parent_children[parent_runtime_id] += 1

        admission = self._wait_for_capacity(blocked, reserve, timeout)
        if not admission:
            return admission, None

        def release() -> None:
            with self._condition:
                if runtime_id not in self._runtime_ids:
                    return
                self._runtime_ids.remove(runtime_id)
                self._decrement(self._session_runtimes, session_id)
                if parent_runtime_id:
                    self._decrement(self._parent_children, parent_runtime_id)
                self._condition.notify_all()

        return admission, RuntimeLease(release)

    def acquire_operation(
        self,
        session_id: str,
        claims: tuple[RuntimeResourceClaim, ...] = (),
        *,
        timeout: float | None = 0.0,
    ) -> tuple[RuntimeAdmission, RuntimeLease | None]:
        """Admit one worker under global, session, and named-resource limits."""

        normalized = tuple(dict.fromkeys(claims))

        def blocked() -> RuntimeAdmission | None:
            if self._active_operations >= self.limits.max_active_operations:
                return RuntimeAdmission.rejected(
                    "global_operation_limit",
                    "Global runtime-operation limit reached.",
                    retryable=True,
                )
            if (
                self._session_operations[session_id]
                >= self.limits.max_active_operations_per_session
            ):
                return RuntimeAdmission.rejected(
                    "session_operation_limit",
                    f"Session runtime-operation limit reached: {session_id}",
                    retryable=True,
                )
            for claim in normalized:
                limit = self._resource_limit(claim)
                if limit is None:
                    continue
                if self._resource_operations[(claim.category, claim.key)] >= limit:
                    return RuntimeAdmission.rejected(
                        f"{claim.category}_operation_limit",
                        f"Runtime resource limit reached: {claim.category}:{claim.key}",
                        retryable=True,
                    )
            return None

        def reserve() -> None:
            self._active_operations += 1
            self._session_operations[session_id] += 1
            for claim in normalized:
                self._resource_operations[(claim.category, claim.key)] += 1

        admission = self._wait_for_capacity(blocked, reserve, timeout)
        if not admission:
            return admission, None

        def release() -> None:
            with self._condition:
                if self._active_operations <= 0:
                    return
                self._active_operations -= 1
                self._decrement(self._session_operations, session_id)
                for claim in normalized:
                    self._decrement(
                        self._resource_operations,
                        (claim.category, claim.key),
                    )
                self._condition.notify_all()

        return admission, RuntimeLease(release)

    def acquire_shell_job(
        self,
        signature: str,
        session_id: str,
        *,
        recovered: bool = False,
    ) -> tuple[RuntimeAdmission, RuntimeLease | None]:
        """Admit one durable job before its spool or supervisor is published.

        Recovered jobs already exist outside this process. They are restored even if
        a newly lowered limit is exceeded; the excess prevents new admission until
        enough recovered work finishes.
        """

        with self._condition:
            if signature in self._shell_job_signatures:
                return (
                    RuntimeAdmission.rejected(
                        "duplicate_shell_job",
                        f"Shell job is already active: {signature}",
                    ),
                    None,
                )
            if not recovered:
                if len(self._shell_job_signatures) >= self.limits.max_active_shell_jobs:
                    return (
                        RuntimeAdmission.rejected(
                            "global_shell_job_limit",
                            "Global active shell-job limit reached.",
                            retryable=True,
                        ),
                        None,
                    )
                if (
                    self._session_shell_jobs[session_id]
                    >= self.limits.max_active_shell_jobs_per_session
                ):
                    return (
                        RuntimeAdmission.rejected(
                            "session_shell_job_limit",
                            f"Session active shell-job limit reached: {session_id}",
                            retryable=True,
                        ),
                        None,
                    )
            self._shell_job_signatures.add(signature)
            self._session_shell_jobs[session_id] += 1

        def release() -> None:
            with self._condition:
                if signature not in self._shell_job_signatures:
                    return
                self._shell_job_signatures.remove(signature)
                self._decrement(self._session_shell_jobs, session_id)
                self._condition.notify_all()

        return RuntimeAdmission.admitted(), RuntimeLease(release)

    def snapshot(self) -> RuntimeSchedulerSnapshot:
        """Return current capacity use for health and diagnostics."""

        with self._condition:
            resources = {
                f"{category}:{key}": count
                for (category, key), count in self._resource_operations.items()
            }
            return RuntimeSchedulerSnapshot(
                active_runtimes=len(self._runtime_ids),
                active_operations=self._active_operations,
                waiting_admissions=self._waiting_admissions,
                session_runtimes=dict(self._session_runtimes),
                session_operations=dict(self._session_operations),
                resource_operations=resources,
                active_shell_jobs=len(self._shell_job_signatures),
                session_shell_jobs=dict(self._session_shell_jobs),
            )

    def _wait_for_capacity(self, blocked, reserve, timeout: float | None) -> RuntimeAdmission:
        """Wait within the bounded scheduler queue, or reject immediately."""

        resolved_timeout = (
            self.limits.admission_timeout_seconds if timeout is None else max(0.0, timeout)
        )
        with self._condition:
            rejection = blocked()
            if rejection is None:
                reserve()
                return RuntimeAdmission.admitted()
            if not rejection.retryable:
                return rejection
            if resolved_timeout <= 0:
                return rejection
            if self._waiting_admissions >= self.limits.max_waiters:
                return RuntimeAdmission.rejected(
                    "admission_queue_full",
                    "Runtime scheduler admission queue is full.",
                    retryable=True,
                )
            deadline = time.monotonic() + resolved_timeout
            self._waiting_admissions += 1
            try:
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        return RuntimeAdmission.rejected(
                            "admission_timeout",
                            "Runtime scheduler admission timed out.",
                            retryable=True,
                        )
                    self._condition.wait(timeout=remaining)
                    rejection = blocked()
                    if rejection is None:
                        reserve()
                        return RuntimeAdmission.admitted()
            finally:
                self._waiting_admissions -= 1

    def _resource_limit(self, claim: RuntimeResourceClaim) -> int | None:
        if claim.category == "shell_execution":
            return self.limits.max_shell_execution_operations_per_session
        if claim.category == "internet_session":
            return self.limits.max_internet_operations_per_session
        if claim.category == "internet_origin":
            return self.limits.max_internet_operations_per_origin
        if claim.category == "tool":
            return self.limits.max_tool_operations
        if claim.category == "provider":
            return self.limits.max_provider_operations
        return None

    @staticmethod
    def _decrement(counter: Counter, key: object) -> None:
        counter[key] -= 1
        if counter[key] <= 0:
            del counter[key]
