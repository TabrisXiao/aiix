"""Focused checks for the reusable RuntimeObject execution wrapper."""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from aiix.domain.models import RuntimeRecord  # noqa: E402
from aiix.domain.protocol import utc_now_iso  # noqa: E402
from aiix.runtime.cancellation import CancellationToken  # noqa: E402
from aiix.runtime.runtime_object import (  # noqa: E402
    RuntimeInstruction,
    RuntimeObject,
    RuntimeOperationContext,
    RuntimeOperationKey,
)
from aiix.storage.filesystem import FilesystemStorageProvider  # noqa: E402


class RecordingModule:
    """Block until released, then consume wrapper-owned instructions."""

    def __init__(self) -> None:
        self.entered = threading.Event()
        self.release = threading.Event()
        self.context: RuntimeOperationContext | None = None
        self.closed = False

    def run(self, context: RuntimeOperationContext, payload):
        self.context = context
        self.entered.set()
        while not self.release.wait(timeout=0.01):
            if context.is_cancelled():
                return {"cancelled": True}
        return {
            "payload": payload,
            "instructions": [
                instruction.payload for instruction in context.drain_instructions()
            ],
        }

    def cancel(self, context: RuntimeOperationContext, reason: str) -> None:
        _ = reason
        context.cancellation.cancel()

    def close(self, reason: str) -> None:
        """Record wrapper-owned module cleanup."""

        _ = reason
        self.closed = True


def _wait_until(predicate, timeout: float = 3.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return False


def main() -> int:
    callback_token = CancellationToken()
    callbacks: list[str] = []
    remove_callback = callback_token.add_callback(lambda: callbacks.append("cancelled"))
    callback_token.cancel()
    callback_token.cancel()
    remove_callback()
    assert callbacks == ["cancelled"]

    with tempfile.TemporaryDirectory() as temp_dir:
        storage = FilesystemStorageProvider(Path(temp_dir))
        timestamp = utc_now_iso()
        record = RuntimeRecord(
            runtime_id="runtime_agent_test",
            runtime_kind="agent",
            session_id="sess_test",
            parent_runtime_id=None,
            signature=None,
            status="created",
            created_at=timestamp,
            updated_at=timestamp,
        )
        module = RecordingModule()
        runtime = RuntimeObject(
            record,
            module,
            storage.runtimes,
            storage.layout.temp_dir,
        )
        results: list[object] = []
        errors: list[BaseException] = []
        key = RuntimeOperationKey("frontend", "sig_one")
        assert runtime.start_operation(
            key,
            {"message": "hello"},
            on_result=results.append,
            on_error=errors.append,
        )
        assert module.entered.wait(timeout=2), "module worker did not start"

        snapshot = runtime.check_status()
        assert snapshot.status == "running"
        assert snapshot.worker_alive
        assert snapshot.active_operations == 1
        assert snapshot.pending_requests == 0

        controller = module.context.requests if module.context is not None else None
        assert controller is not None
        controller.plan("download", {"url": "example"})
        controller.plan("unpack", {"path": "archive"}, depends_on=("download",))
        assert [request.signature for request in controller.ready()] == ["download"]
        controller.mark_dispatched("download")
        controller.complete("download", {"path": "archive"}, success=True)
        assert [request.signature for request in controller.ready()] == ["unpack"]
        controller.mark_dispatched("unpack")
        controller.complete("unpack", {"ok": False}, success=False)
        assert runtime.check_status().pending_requests == 0
        controller.forget(("download", "unpack"))

        controller.plan("first", {})
        controller.plan("dependent", {}, depends_on=("first",))
        controller.mark_dispatched("first")
        controller.complete("first", {"error": "failed"}, success=False)
        assert controller.get("dependent").status == "cancelled"
        controller.forget(("first", "dependent"))

        controller.plan("signed-response", {"tool": "shell"})
        controller.mark_dispatched("signed-response")
        delivered: list[object] = []
        response_waiter = threading.Thread(
            target=lambda: delivered.append(
                controller.await_response("signed-response", timeout=2.0)
            )
        )
        response_waiter.start()
        controller.complete("signed-response", {"success": True}, success=True)
        response_waiter.join(timeout=2.0)
        assert delivered == [{"success": True}]
        controller.forget(("signed-response",))
        try:
            controller.plan("signed-response", {})
        except ValueError:
            pass
        else:
            raise AssertionError("A runtime signature was reused after completion.")

        controller.plan("cancelled-response", {})
        controller.mark_dispatched("cancelled-response")
        cancelled_wait: list[str] = []

        def await_cancelled_response() -> None:
            try:
                controller.await_response("cancelled-response", timeout=2.0)
            except RuntimeError as exc:
                cancelled_wait.append(str(exc))

        cancel_waiter = threading.Thread(target=await_cancelled_response)
        cancel_waiter.start()
        controller.cancel_all()
        cancel_waiter.join(timeout=2.0)
        assert cancelled_wait and "cancelled-response" in cancelled_wait[0]
        controller.forget(("cancelled-response",))

        runtime.queue_instruction(RuntimeInstruction("sig_instruction", "more context"))
        assert runtime.check_status().pending_instructions == 1
        module.release.set()
        assert _wait_until(lambda: runtime.check_status().status == "idle")
        assert not errors
        assert results == [
            {
                "payload": {"message": "hello"},
                "instructions": ["more context"],
            }
        ]
        assert module.context is not None
        assert module.context.artifact_dir.is_dir()
        assert "temp" in module.context.artifact_dir.parts

        stored = storage.runtimes.load(runtime.runtime_id)
        assert stored is not None and stored.status == "idle"
        raw = json.loads(
            storage.layout.runtime_path(runtime.runtime_id).read_text(encoding="utf-8")
        )
        assert "result" not in raw and "error" not in raw

        runtime.request_cancel("test complete")
        assert runtime.check_status().status == "cancelled"
        assert module.closed
        print("runtime object lifecycle checks passed")
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
