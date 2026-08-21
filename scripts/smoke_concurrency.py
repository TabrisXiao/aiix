"""In-process smoke test for the always-on Orchestrator.

This drives the orchestrator directly through its `EventBus` (no transport) with a
gateway that blocks inside the model call, so the three concurrency behaviors can be
observed deterministically instead of racing on timing:

1. instruction - a second RUN_MESSAGE is queued on the active agent runtime.
2. parallel   - a status check is answered while a run is still active.
3. interrupt  - RUN_STOP (emergency plane) unwinds the active run to `interrupted`.
"""

from __future__ import annotations

import sys
import threading
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from aiix.bootstrap import build_orchestrator  # noqa: E402
from aiix_interface import InterfaceInbox  # noqa: E402
from aiix.domain.protocol import new_message_id  # noqa: E402
from aiix.orchestration.event_contract import (  # noqa: E402
    Empty,
    Event,
    EventType,
    Payload,
    RunMessage,
    SessionCreate,
    Source,
    WorkspaceInit,
)
from aiix.runtime.mock_gateway import MockModelGateway  # noqa: E402
from aiix.runtime.runtime_modules import AgentRuntimeModule  # noqa: E402


class BlockingGateway(MockModelGateway):
    """Mock gateway that blocks the model call until explicitly released."""

    def __init__(self) -> None:
        super().__init__()
        self._entered = threading.Event()
        self._release = threading.Event()

    def wait_until_in_model_call(self, timeout: float = 5.0) -> bool:
        return self._entered.wait(timeout=timeout)

    def release(self) -> None:
        self._release.set()

    def complete_for_session(self, session_config, messages, tools, system_prompt=None):
        self._entered.set()
        self._release.wait(timeout=5.0)
        return super().complete_for_session(
            session_config=session_config,
            messages=messages,
            tools=tools,
            system_prompt=system_prompt,
        )

    def complete_context(self, context):
        self._entered.set()
        self._release.wait(timeout=5.0)
        return super().complete_context(context)


def _send(bus, event_type: EventType, payload: Payload, session_id: str | None = None) -> Event:
    """Build one frontend event and route it to the plane its type calls for."""

    event = Event(
        type=event_type,
        source=Source.FRONTEND,
        payload=payload,
        request_id=new_message_id("req"),
        session_id=session_id,
    )
    bus.submit(event)
    return event


class Collector:
    """Attach as a frontend and record every contract event addressed to it."""

    def __init__(self, orchestrator) -> None:
        self._inbox = InterfaceInbox()
        orchestrator.attach_interface(self._inbox.deliver)
        self._lock = threading.Lock()
        self.control: list[Event] = []
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def _loop(self) -> None:
        while not self._stop.is_set():
            item = self._inbox.poll(timeout=0.1)
            if isinstance(item, Event):
                with self._lock:
                    self.control.append(item)

    def types(self) -> list[EventType]:
        with self._lock:
            return [event.type for event in self.control]

    def wait_for_type(self, event_type: EventType, timeout: float = 5.0) -> bool:
        deadline = time.time() + timeout
        while time.time() < deadline:
            if event_type in self.types():
                return True
            time.sleep(0.01)
        return False

    def wait_for_summary(self, summary: str, timeout: float = 5.0) -> bool:
        deadline = time.time() + timeout
        while time.time() < deadline:
            with self._lock:
                for event in self.control:
                    if getattr(event.payload, "summary", None) == summary:
                        return True
            time.sleep(0.01)
        return False

    def saw_interrupted(self) -> bool:
        with self._lock:
            return any(
                event.type is EventType.RUN_RESPONSE
                and getattr(event.payload, "mode", None) == "interrupted"
                for event in self.control
            )

    def wait_for_instruction_status(
        self,
        status: str,
        timeout: float = 5.0,
    ) -> bool:
        """Wait for one agent-instruction lifecycle state."""

        deadline = time.time() + timeout
        while time.time() < deadline:
            with self._lock:
                if any(
                    event.type is EventType.AGENT_INSTRUCTION
                    and getattr(event.payload, "status", None) == status
                    for event in self.control
                ):
                    return True
            time.sleep(0.01)
        return False

    def find_session_id(self) -> str:
        with self._lock:
            for event in self.control:
                if event.type is EventType.ACCEPTED and event.session_id:
                    return event.session_id
        raise AssertionError("no accepted session id observed")

    def request_types(self, request_id: str | None) -> list[EventType]:
        """Return output types for one request in observed order."""

        with self._lock:
            return [
                event.type
                for event in self.control
                if event.request_id == request_id
            ]

    def stop(self) -> None:
        self._stop.set()


def main() -> int:
    import tempfile

    with tempfile.TemporaryDirectory() as temp_dir:
        gateway = BlockingGateway()
        orchestrator, bus = build_orchestrator(model_gateway=gateway)
        collector = Collector(orchestrator)
        loop = threading.Thread(target=orchestrator.run_forever, name="orch", daemon=True)
        loop.start()

        try:
            _send(bus, EventType.WORKSPACE_INIT, WorkspaceInit(path=temp_dir))
            assert collector.wait_for_type(
                EventType.WORKSPACE_STATUS
            ), "workspace was not initialized"

            _send(
                bus,
                EventType.SESSION_CREATE,
                SessionCreate(session_config={"agent_category": "general_assistant"}),
            )
            assert collector.wait_for_type(EventType.SESSION_STATUS), "session was not created"
            session_id = collector.find_session_id()
            context = orchestrator.context
            assert context is not None and not hasattr(context, "runtime")
            session = context.session_service.get_session(session_id)
            main_runtime = context.runtime_registry.get(session.main_runtime_id)
            assert main_runtime is not None
            assert isinstance(main_runtime.module, AgentRuntimeModule)
            assert main_runtime.module.engine is not None

            _send(bus, EventType.RUN_MESSAGE, RunMessage(content="hello"), session_id)
            assert gateway.wait_until_in_model_call(), "run worker never reached the model call"
            assert collector.wait_for_type(EventType.AGENT_INFERENCE), "run never started inference"

            # 1. Instruction: a second message is queued on the active runtime.
            instruction_request = _send(
                bus,
                EventType.RUN_MESSAGE,
                RunMessage(content="again"),
                session_id,
            )
            assert collector.wait_for_instruction_status("queued"), (
                "expected the second message to be queued as an instruction"
            )
            instruction_types = collector.request_types(instruction_request.request_id)
            assert instruction_types.index(EventType.ACCEPTED) < instruction_types.index(
                EventType.AGENT_INSTRUCTION
            ), "instruction lifecycle was emitted before its accepted handshake"
            print("instruction queue: ok")

            # 2. Parallel: a status check is answered while the run is active.
            _send(bus, EventType.STATUS_CHECK, Empty())
            assert collector.wait_for_type(
                EventType.BACKEND_STATUS
            ), "status check blocked by active run"
            print("parallel status check: ok")

            # 3. Interrupt: RUN_STOP on the emergency plane cancels the active run.
            # Wait for the stop to be acknowledged (token cancelled) before releasing
            # the model call, so the run reliably unwinds at its next checkpoint.
            _send(bus, EventType.RUN_STOP, Empty(), session_id)
            assert collector.wait_for_summary("Run interrupt requested."), "run.stop was not accepted"
            gateway.release()
            deadline = time.time() + 5.0
            interrupted = False
            while time.time() < deadline:
                if collector.saw_interrupted():
                    interrupted = True
                    break
                time.sleep(0.01)
            assert interrupted, "run.stop did not interrupt the active run"
            assert collector.wait_for_instruction_status("rejected"), (
                "queued instruction was not rejected with the interrupted turn"
            )
            print("interrupt: ok")

            print("concurrency smoke test passed")
            return 0
        finally:
            collector.stop()
            bus.close_input()
            loop.join(timeout=5)


if __name__ == "__main__":
    raise SystemExit(main())
