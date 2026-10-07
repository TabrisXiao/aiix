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

from aiix.domain.models import RuntimeRecord, runtime_summary_status  # noqa: E402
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


def _record(runtime_id: str, runtime_kind: str = "agent") -> RuntimeRecord:
    timestamp = utc_now_iso()
    return RuntimeRecord(
        runtime_id=runtime_id,
        runtime_kind=runtime_kind,
        session_id="sess_test",
        parent_runtime_id=None,
        signature=None,
        status="idle",
        created_at=timestamp,
        updated_at=timestamp,
    )


def _check_status_model(storage: FilesystemStorageProvider) -> None:
    """Cover `finished`, `error`, and the summary mapping of the four statuses."""

    # A one-shot runtime that returns is `lost`, and the summary says it finished.
    module = RecordingModule()
    module.release.set()
    one_shot = RuntimeObject(
        _record("runtime_subagent_done", "subagent"),
        module,
        storage.runtimes,
        storage.layout.temp_artifact_root,
        persistent=False,
    )
    assert one_shot.start_operation(
        RuntimeOperationKey("frontend", "sig_done"),
        {},
        on_result=lambda _: None,
        on_error=lambda _: None,
    )
    assert _wait_until(lambda: one_shot.check_status().status == "lost")
    assert one_shot.check_status().end_reason == "finished"
    stored = storage.runtimes.load("runtime_subagent_done")
    assert stored is not None and stored.summary_status == "finished"

    # An active runtime whose worker vanished is `error`: still registered, refusing
    # work, and still stoppable, which then ends it as terminated.
    broken = RuntimeObject(
        _record("runtime_agent_broken"),
        RecordingModule(),
        storage.runtimes,
        storage.layout.temp_artifact_root,
    )
    broken._transition("active")  # noqa: SLF001 - simulate the divergence
    assert broken.check_status().status == "error"
    admission = broken.start_operation(
        RuntimeOperationKey("frontend", "sig_refused"),
        {},
        on_result=lambda _: None,
        on_error=lambda _: None,
    )
    assert not admission and admission.code == "runtime_error"
    broken.request_cancel("stop broken runtime")
    assert broken.check_status().status == "lost"
    assert broken.check_status().end_reason == "terminated"

    # Unaccounted ends stay `lost`; live statuses pass through the summary.
    assert runtime_summary_status("lost", None) == "lost"
    assert runtime_summary_status("idle", None) == "idle"
    assert runtime_summary_status("error", None) == "error"

    # Records from before the four-status model still load.
    legacy = _record("runtime_legacy").to_dict()
    legacy.pop("end_reason")
    for old, expected, summary in (
        ("starting", "idle", "idle"),
        ("running", "active", "active"),
        ("terminating", "active", "active"),
        ("terminated", "lost", "terminated"),
    ):
        loaded = RuntimeRecord.from_dict(dict(legacy, status=old))
        assert (loaded.status, loaded.summary_status) == (expected, summary), old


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
            status="idle",
            created_at=timestamp,
            updated_at=timestamp,
        )
        module = RecordingModule()
        runtime = RuntimeObject(
            record,
            module,
            storage.runtimes,
            storage.layout.temp_artifact_root,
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
        assert snapshot.status == "active"
        assert snapshot.worker_alive
        assert snapshot.active_operations == 1
        assert snapshot.pending_requests == 0

        controller = module.context.requests if module.context is not None else None
        assert controller is not None
        controller.plan("download", {"url": "example"})
        controller.plan("unpack", {"path": "archive"}, depends_on=("download",))
        assert [request.signature for request in controller.ready()] == ["download"]
        controller.mark_dispatched("download")
        controller.respond("download", {"path": "archive"}, final=True, success=True)
        assert [request.signature for request in controller.ready()] == ["unpack"]
        controller.mark_dispatched("unpack")
        controller.respond("unpack", {"ok": False}, final=True, success=False)
        assert runtime.check_status().pending_requests == 0
        controller.forget(("download", "unpack"))

        # A failed dependency is still a *closed* dependency, so its dependents are
        # released rather than cancelled — they get to read the failure and decide.
        # Only cancellation cascades, because nothing ever reported on that work.
        controller.plan("first", {})
        controller.plan("dependent", {}, depends_on=("first",))
        controller.mark_dispatched("first")
        controller.respond("first", {"error": "failed"}, final=True, success=False)
        assert controller.get("first").status == "failed"
        assert controller.get("dependent").status == "planned"
        assert [request.signature for request in controller.ready()] == ["dependent"]
        assert controller.get("first").response == {"error": "failed"}
        controller.mark_dispatched("dependent")
        controller.respond("dependent", {"ok": True}, final=True, success=True)
        controller.forget(("first", "dependent"))

        controller.plan("abandoned", {})
        controller.plan("after-abandoned", {}, depends_on=("abandoned",))
        controller.mark_dispatched("abandoned")
        assert controller.cancel("abandoned") is True
        assert controller.get("after-abandoned").status == "cancelled"
        assert [request.signature for request in controller.ready()] == []
        controller.forget(("abandoned", "after-abandoned"))

        # Acceptance is a handshake, not a response: the request stays open, and only
        # a final response closes it. Non-final responses are not accumulated — only
        # the latest is retained, so a long-lived request cannot grow without bound.
        controller.plan("multi", {"tool": "shell"})
        controller.plan("after-multi", {}, depends_on=("multi",))
        controller.mark_dispatched("multi")
        controller.mark_accepted("multi")
        assert controller.get("multi").status == "accepted"
        controller.respond("multi", {"runtime_id": "sig_job_1"}, final=False)
        controller.respond("multi", {"progress": 2}, final=False)
        assert controller.get("multi").status == "accepted"
        assert controller.get("multi").latest_partial == {"progress": 2}
        assert controller.get("multi").response is None
        assert runtime.check_status().pending_requests == 2
        # A dependency unblocks on close, never on a partial: more is still coming.
        assert [request.signature for request in controller.ready()] == []
        controller.respond("multi", {"done": True}, final=True, success=True)
        assert controller.get("multi").status == "succeeded"
        assert controller.get("multi").response == {"done": True}
        assert [request.signature for request in controller.ready()] == ["after-multi"]
        controller.cancel("after-multi")
        controller.forget(("multi", "after-multi"))

        controller.plan("signed-response", {"tool": "shell"})
        controller.mark_dispatched("signed-response")
        delivered: list[object] = []
        response_waiter = threading.Thread(
            target=lambda: delivered.append(
                controller.await_response("signed-response", timeout=2.0)
            )
        )
        response_waiter.start()
        controller.respond("signed-response", {"success": True}, final=True, success=True)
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

        runtime.queue_instruction(RuntimeInstruction("sig_first", "first"))
        runtime.queue_instruction(RuntimeInstruction("sig_second", "second"))
        runtime.queue_instruction(RuntimeInstruction("sig_third", "third"))
        assert [
            item.payload for item in runtime.drain_instructions(max_items=1)
        ] == ["first"]
        assert runtime.check_status().pending_instructions == 2
        assert [item.payload for item in runtime.drain_instructions()] == [
            "second",
            "third",
        ]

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
        assert runtime.check_status().status == "lost"
        assert runtime.check_status().end_reason == "terminated"
        stored = storage.runtimes.load(runtime.runtime_id)
        assert stored is not None and stored.summary_status == "terminated"
        assert module.closed
        _check_status_model(storage)
        print("runtime object lifecycle checks passed")
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
