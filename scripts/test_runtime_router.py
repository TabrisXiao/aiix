"""Verify typed, session-scoped runtime control and result routing."""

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
from aiix.runtime.runtime_router import (  # noqa: E402
    RuntimeCancel,
    RuntimeEmpty,
    RuntimeMessage,
    RuntimeMessageType,
    RuntimeResult,
    RuntimeRouteError,
    RuntimeRouter,
    RuntimeStatus,
)
from aiix.storage.filesystem import FilesystemStorageProvider  # noqa: E402


class InstructionModule:
    """Hold one operation until the test allows a safe-checkpoint drain."""

    def __init__(self) -> None:
        self.entered = threading.Event()
        self.release = threading.Event()

    def run(self, context: RuntimeOperationContext, payload: object) -> object:
        self.entered.set()
        self.release.wait(timeout=3.0)
        return {
            "payload": payload,
            "instructions": [
                instruction.payload for instruction in context.drain_instructions()
            ],
        }


class IdleModule:
    """Provide a module for a persistent runtime with no test operation."""

    def run(self, context: RuntimeOperationContext, payload: object) -> object:
        _ = context
        return payload


class CancelModule:
    """Observe wrapper-owned cancellation without external thread management."""

    def __init__(self) -> None:
        self.entered = threading.Event()

    def run(self, context: RuntimeOperationContext, payload: object) -> object:
        _ = payload
        self.entered.set()
        while not context.is_cancelled():
            time.sleep(0.005)
        return {"cancelled": True}

    def cancel(self, context: RuntimeOperationContext, reason: str) -> None:
        _ = reason
        context.cancellation.cancel()


def _message(
    message_type: RuntimeMessageType,
    *,
    source: str | None,
    target: str,
    signature: str,
    payload: object,
    session_id: str = "sess_route",
) -> RuntimeMessage:
    return RuntimeMessage(
        message_type=message_type,
        source_runtime_id=source,
        target_runtime_id=target,
        session_id=session_id,
        signature=signature,
        payload=payload,
    )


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
        registry = RuntimeRegistry(
            storage.runtimes,
            storage.layout.temp_artifact_root,
        )
        instruction_module = InstructionModule()
        agent = registry.create(
            runtime_kind="agent",
            session_id="sess_route",
            runtime_id="runtime_agent_route",
            module=instruction_module,
        )
        tool = registry.create(
            runtime_kind="shell_execution",
            session_id="sess_route",
            runtime_id="runtime_tool_route",
            module=IdleModule(),
        )
        router = RuntimeRouter(registry)

        status_reply = router.route(
            _message(
                RuntimeMessageType.STATUS_GET,
                source=tool.runtime_id,
                target=agent.runtime_id,
                signature="sig_status",
                payload=RuntimeEmpty(),
            )
        )
        assert status_reply.message_type is RuntimeMessageType.STATUS
        assert status_reply.signature == "sig_status"
        assert status_reply.target_runtime_id == tool.runtime_id
        assert isinstance(status_reply.payload, RuntimeStatus)
        assert status_reply.payload.value.status == "idle"

        missing_reply = router.route(
            _message(
                RuntimeMessageType.STATUS_GET,
                source=tool.runtime_id,
                target="runtime_missing",
                signature="sig_missing",
                payload=RuntimeEmpty(),
            )
        )
        assert missing_reply.message_type is RuntimeMessageType.NOT_FOUND

        other = registry.create(
            runtime_kind="agent",
            session_id="sess_other",
            runtime_id="runtime_agent_other",
            module=IdleModule(),
        )
        cross_session = router.route(
            _message(
                RuntimeMessageType.STATUS_GET,
                source=tool.runtime_id,
                target=other.runtime_id,
                signature="sig_cross",
                payload=RuntimeEmpty(),
            )
        )
        assert cross_session.message_type is RuntimeMessageType.ERROR
        assert isinstance(cross_session.payload, RuntimeRouteError)
        assert "Cross-session" in cross_session.payload.message

        agent.requests.plan("sig_result", {"tool": "shell"})
        agent.requests.mark_dispatched("sig_result")

        # A non-final result routes like any other but leaves the request open, so a
        # waiter must not be released by it.
        partial_reply = router.route(
            _message(
                RuntimeMessageType.RESULT,
                source=tool.runtime_id,
                target=agent.runtime_id,
                signature="sig_result",
                payload=RuntimeResult(
                    {"runtime_id": "sig_job_1"},
                    success=True,
                    final=False,
                ),
            )
        )
        assert partial_reply.message_type is RuntimeMessageType.ACCEPTED
        assert agent.requests.get("sig_result").status not in {
            "succeeded",
            "failed",
            "cancelled",
        }
        assert agent.requests.get("sig_result").latest_partial == {
            "runtime_id": "sig_job_1"
        }

        result_reply = router.route(
            _message(
                RuntimeMessageType.RESULT,
                source=tool.runtime_id,
                target=agent.runtime_id,
                signature="sig_result",
                payload=RuntimeResult({"success": True}, success=True),
            )
        )
        assert result_reply.message_type is RuntimeMessageType.ACCEPTED
        assert agent.requests.await_response("sig_result", timeout=1.0) == {
            "success": True
        }
        agent.requests.forget(("sig_result",))

        operation_results: list[object] = []
        assert agent.start_operation(
            RuntimeOperationKey("frontend", "sig_turn"),
            {"message": "hello"},
            on_result=operation_results.append,
            on_error=lambda exc: (_ for _ in ()).throw(exc),
        )
        assert instruction_module.entered.wait(timeout=2.0)
        # Delivery is no longer the router's job — it is a port's, and the ordering
        # guarantee moved with it (`Port.send(..., on_queued=...)`, covered in
        # `test_ports.py`). What is still this test's business is the *runtime*
        # behaviour underneath: an instruction accepted while an operation is running
        # is applied at the next safe checkpoint and shows up in that operation's
        # result.
        delivery_order: list[str] = []
        agent.queue_instruction(
            RuntimeInstruction("sig_instruction", "more context"),
            on_queued=lambda: delivery_order.append("accepted"),
        )
        assert delivery_order == ["accepted"]
        instruction_module.release.set()
        assert _wait_until(lambda: agent.check_status().status == "idle")
        assert operation_results == [
            {
                "payload": {"message": "hello"},
                "instructions": ["more context"],
            }
        ]

        cancel_module = CancelModule()
        job = registry.create(
            runtime_kind="subagent",
            session_id="sess_route",
            runtime_id="runtime_subagent_route",
            parent_runtime_id=agent.runtime_id,
            signature="sig_job",
            module=cancel_module,
            persistent=False,
        )
        assert job.start_operation(
            RuntimeOperationKey(agent.runtime_id, "sig_job"),
            None,
            on_result=lambda _result: None,
            on_error=lambda exc: (_ for _ in ()).throw(exc),
        )
        assert cancel_module.entered.wait(timeout=2.0)
        cancel_reply = router.route(
            _message(
                RuntimeMessageType.CANCEL,
                source=agent.runtime_id,
                target=job.runtime_id,
                signature="sig_cancel_job",
                payload=RuntimeCancel("test cancellation"),
            )
        )
        assert cancel_reply.message_type is RuntimeMessageType.ACCEPTED
        assert _wait_until(lambda: job.check_status().status == "lost")
        assert job.check_status().end_reason == "terminated"
        assert job.wait(timeout=2.0)
        assert registry.remove_terminal(job.runtime_id)

        stored_status = router.route(
            _message(
                RuntimeMessageType.STATUS_GET,
                source=agent.runtime_id,
                target=job.runtime_id,
                signature="sig_stored_status",
                payload=RuntimeEmpty(),
            )
        )
        assert stored_status.message_type is RuntimeMessageType.STATUS
        assert isinstance(stored_status.payload, RuntimeStatus)
        assert stored_status.payload.value.status == "lost"
        assert stored_status.payload.value.summary_status == "terminated"

        registry.stop_all("test complete")
        print("runtime router control checks passed")
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
