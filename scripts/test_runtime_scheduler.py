"""Focused checks for bounded runtime admission and mailboxes."""

from __future__ import annotations

import sys
import tempfile
import threading
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from aiix.runtime.runtime_object import (  # noqa: E402
    RuntimeInstruction,
    RuntimeOperationContext,
    RuntimeOperationKey,
)
from aiix.runtime.runtime_registry import RuntimeRegistry  # noqa: E402
from aiix.runtime.runtime_scheduler import (  # noqa: E402
    RuntimeAdmissionError,
    RuntimeMailboxFullError,
    RuntimeResourceClaim,
    RuntimeScheduler,
    RuntimeSchedulerLimits,
)
from aiix.storage.filesystem import FilesystemStorageProvider  # noqa: E402


class BlockingModule:
    """Hold operations until the test releases them."""

    def __init__(self) -> None:
        self.entered = threading.Event()
        self.release = threading.Event()

    def run(self, context: RuntimeOperationContext, payload: object) -> object:
        self.entered.set()
        while not self.release.wait(0.01):
            if context.is_cancelled():
                return {"cancelled": True}
        return payload

    def cancel(self, context: RuntimeOperationContext, reason: str) -> None:
        _ = reason
        context.cancellation.cancel()
        self.release.set()


def _limits(**overrides: object) -> RuntimeSchedulerLimits:
    values = RuntimeSchedulerLimits().__dict__ if hasattr(RuntimeSchedulerLimits(), "__dict__") else {
        field: getattr(RuntimeSchedulerLimits(), field)
        for field in RuntimeSchedulerLimits.__dataclass_fields__
    }
    values.update(overrides)
    return RuntimeSchedulerLimits(**values)


def _wait_until(predicate, timeout: float = 3.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return False


def main() -> int:
    with tempfile.TemporaryDirectory() as temp_dir:
        storage = FilesystemStorageProvider(Path(temp_dir))
        scheduler = RuntimeScheduler(
            _limits(
                max_active_runtimes=10,
                max_active_runtimes_per_session=10,
                max_child_runtimes_per_parent=1,
                max_active_operations=1,
                max_active_operations_per_session=1,
                max_provider_operations=1,
                max_instructions_per_runtime=1,
                max_requests_per_runtime=1,
            )
        )
        registry = RuntimeRegistry(
            storage.runtimes,
            storage.layout.temp_dir,
            scheduler=scheduler,
        )

        first_module = BlockingModule()
        first = registry.create(
            runtime_kind="agent",
            session_id="sess_limits",
            runtime_id="runtime_first",
            module=first_module,
            max_operations=2,
        )
        child = registry.create(
            runtime_kind="subagent",
            session_id="sess_limits",
            runtime_id="runtime_child",
            parent_runtime_id=first.runtime_id,
            signature="child_one",
            module=BlockingModule(),
            persistent=False,
        )
        try:
            registry.create(
                runtime_kind="subagent",
                session_id="sess_limits",
                runtime_id="runtime_rejected",
                parent_runtime_id=first.runtime_id,
                signature="child_two",
                module=BlockingModule(),
                persistent=False,
            )
        except RuntimeAdmissionError as exc:
            assert exc.admission.code == "parent_child_runtime_limit"
        else:
            raise AssertionError("A saturated runtime registry admitted a child.")
        assert storage.runtimes.load("runtime_rejected") is None
        assert not (storage.layout.temp_dir / "operations" / "runtime_rejected").exists()

        child.request_cancel("release runtime capacity")
        assert scheduler.snapshot().active_runtimes == 1

        runtime_limit_scheduler = RuntimeScheduler(
            _limits(max_active_runtimes=1)
        )
        admitted_runtime, runtime_lease = runtime_limit_scheduler.acquire_runtime(
            "one", "session", None
        )
        assert admitted_runtime and runtime_lease is not None
        rejected_runtime, rejected_lease = runtime_limit_scheduler.acquire_runtime(
            "two", "other_session", None
        )
        assert not rejected_runtime
        assert rejected_runtime.code == "global_runtime_limit"
        assert rejected_lease is None
        runtime_lease.release()

        waiting_scheduler = RuntimeScheduler(
            _limits(max_active_runtimes=1, admission_timeout_seconds=1.0)
        )
        waiting_registry = RuntimeRegistry(
            storage.runtimes,
            storage.layout.temp_dir,
            scheduler=waiting_scheduler,
        )
        held_runtime = waiting_registry.create(
            runtime_kind="agent",
            session_id="waiting_session",
            runtime_id="runtime_wait_held",
            module=BlockingModule(),
        )
        created_after_wait: list[object] = []

        def create_after_release() -> None:
            created_after_wait.append(
                waiting_registry.create(
                    runtime_kind="agent",
                    session_id="waiting_session_two",
                    runtime_id="runtime_wait_next",
                    module=BlockingModule(),
                    admission_timeout=None,
                )
            )

        runtime_waiter = threading.Thread(target=create_after_release)
        runtime_waiter.start()
        assert _wait_until(
            lambda: waiting_scheduler.snapshot().waiting_admissions == 1
        )
        held_runtime.request_cancel("release waited runtime admission")
        runtime_waiter.join(timeout=2.0)
        assert created_after_wait
        created_after_wait[0].request_cancel("waiting test complete")

        resource_scheduler = RuntimeScheduler(
            _limits(
                max_active_operations=4,
                max_active_operations_per_session=4,
                max_provider_operations=1,
            )
        )
        provider_admission, provider_lease = resource_scheduler.acquire_operation(
            "session",
            (RuntimeResourceClaim("provider", "openai"),),
        )
        assert provider_admission and provider_lease is not None
        provider_rejection, no_provider_lease = resource_scheduler.acquire_operation(
            "other_session",
            (RuntimeResourceClaim("provider", "openai"),),
        )
        assert provider_rejection.code == "provider_operation_limit"
        assert no_provider_lease is None
        provider_lease.release()

        shell_scheduler = RuntimeScheduler(
            _limits(max_active_shell_jobs=2, max_active_shell_jobs_per_session=1)
        )
        first_job, first_job_lease = shell_scheduler.acquire_shell_job(
            "sig_shell_one", "session_one"
        )
        assert first_job and first_job_lease is not None
        same_session, no_same_session_lease = shell_scheduler.acquire_shell_job(
            "sig_shell_two", "session_one"
        )
        assert same_session.code == "session_shell_job_limit"
        assert no_same_session_lease is None
        second_job, second_job_lease = shell_scheduler.acquire_shell_job(
            "sig_shell_three", "session_two"
        )
        assert second_job and second_job_lease is not None
        global_job, no_global_job_lease = shell_scheduler.acquire_shell_job(
            "sig_shell_four", "session_three"
        )
        assert global_job.code == "global_shell_job_limit"
        assert no_global_job_lease is None
        recovered_job, recovered_job_lease = shell_scheduler.acquire_shell_job(
            "sig_shell_recovered", "session_three", recovered=True
        )
        assert recovered_job and recovered_job_lease is not None
        assert shell_scheduler.snapshot().active_shell_jobs == 3
        for lease in (first_job_lease, second_job_lease, recovered_job_lease):
            lease.release()
        assert shell_scheduler.snapshot().active_shell_jobs == 0

        results: list[object] = []
        first_admission = first.start_operation(
            RuntimeOperationKey("frontend", "first"),
            {"one": True},
            on_result=results.append,
            on_error=lambda exc: (_ for _ in ()).throw(exc),
            resource_claims=(RuntimeResourceClaim("provider", "openai"),),
        )
        assert first_admission and first_module.entered.wait(2.0)

        rejected = first.start_operation(
            RuntimeOperationKey("frontend", "rejected"),
            {"two": True},
            on_result=results.append,
            on_error=lambda _exc: None,
            resource_claims=(RuntimeResourceClaim("provider", "openai"),),
        )
        assert not rejected
        assert rejected.code == "global_operation_limit"
        rejected_artifact = (
            storage.layout.temp_dir
            / "operations"
            / first.runtime_id
            / "frontend_rejected"
        )
        assert not rejected_artifact.exists()

        waited_module = BlockingModule()
        waiter_result: list[object] = []

        def wait_for_admission() -> None:
            waiter_result.append(
                first.start_operation(
                    RuntimeOperationKey("frontend", "waited"),
                    {"waited": True},
                    on_result=results.append,
                    on_error=lambda _exc: None,
                    resource_claims=(RuntimeResourceClaim("provider", "openai"),),
                    admission_timeout=1.0,
                )
            )

        # Swap only the domain module after the first worker has captured its
        # bound method; this makes the second operation independently controllable.
        first.module = waited_module
        waiter = threading.Thread(target=wait_for_admission)
        waiter.start()
        assert _wait_until(lambda: scheduler.snapshot().waiting_admissions == 1)
        first_module.release.set()
        waiter.join(timeout=2.0)
        assert waiter_result and waiter_result[0]
        assert waited_module.entered.wait(2.0)

        first.queue_instruction(RuntimeInstruction("instruction_one", "one"))
        try:
            first.queue_instruction(RuntimeInstruction("instruction_two", "two"))
        except RuntimeMailboxFullError as exc:
            assert exc.mailbox == "instruction"
        else:
            raise AssertionError("The instruction mailbox exceeded its bound.")

        first.requests.plan("request_one", {})
        try:
            first.requests.plan_independent_group(
                (("request_two", {}), ("request_three", {}))
            )
        except RuntimeMailboxFullError as exc:
            assert exc.mailbox == "request"
        else:
            raise AssertionError("The request mailbox exceeded its bound.")
        try:
            first.requests.get("request_two")
        except KeyError:
            pass
        else:
            raise AssertionError("An overloaded request group was partially planned.")
        first.requests.cancel_all()
        first.requests.forget(("request_one",))

        waited_module.release.set()
        assert _wait_until(lambda: scheduler.snapshot().active_operations == 0)
        first.request_cancel("test complete")
        assert scheduler.snapshot().active_runtimes == 0
        print("runtime scheduler and mailbox checks passed")
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
