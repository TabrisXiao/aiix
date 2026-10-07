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
    Payload,
    RunMessage,
    SessionCreate,
    Source,
    WorkspaceInit,
    build_workflow_package,
)
from aiix.orchestration.ports import (  # noqa: E402
    InterfaceEndpoint,
    OrchestratorEndpoint,
    PortPackage,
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


def _send(
    bus,
    data_type: InterfaceEndpoint.PortDataType,
    payload: Payload,
    session_id: str | None = None,
) -> PortPackage:
    """Build one frontend package and route it to its priority plane."""

    package = build_workflow_package(
        OrchestratorEndpoint.PortDataType(data_type.value),
        payload,
        source=Source.FRONTEND,
        signature=new_message_id("sig"),
        session_id=session_id,
    )
    bus.submit(package)
    return package


class Collector:
    """Attach as a frontend and record every contract event addressed to it."""

    def __init__(self, orchestrator) -> None:
        self._inbox = InterfaceInbox()
        orchestrator.attach_interface(self._inbox.deliver)
        self._lock = threading.Lock()
        self.control: list[PortPackage] = []
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def _loop(self) -> None:
        while not self._stop.is_set():
            item = self._inbox.poll(timeout=0.1)
            if isinstance(item, PortPackage):
                with self._lock:
                    self.control.append(item)

    def types(self) -> list[InterfaceEndpoint.PortDataType]:
        with self._lock:
            return [package.data_type for package in self.control]

    def wait_for_type(
        self,
        data_type: InterfaceEndpoint.PortDataType,
        timeout: float = 5.0,
    ) -> bool:
        deadline = time.time() + timeout
        while time.time() < deadline:
            if data_type in self.types():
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
                event.data_type is InterfaceEndpoint.PortDataType.RUN_RESPONSE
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
                    event.data_type is InterfaceEndpoint.PortDataType.AGENT_INSTRUCTION
                    and getattr(event.payload, "status", None) == status
                    for event in self.control
                ):
                    return True
            time.sleep(0.01)
        return False

    def find_session_id(self) -> str:
        with self._lock:
            for event in self.control:
                if (
                    event.data_type is InterfaceEndpoint.PortDataType.ACCEPTED
                    and event.session_id
                ):
                    return event.session_id
        raise AssertionError("no accepted session id observed")

    def request_types(
        self,
        signature: str | None,
    ) -> list[InterfaceEndpoint.PortDataType]:
        """Return output types for one request in observed order."""

        with self._lock:
            return [
                event.data_type
                for event in self.control
                if event.signature == signature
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
            _send(
                bus,
                InterfaceEndpoint.PortDataType.WORKSPACE_INIT,
                WorkspaceInit(path=temp_dir),
            )
            assert collector.wait_for_type(
                InterfaceEndpoint.PortDataType.WORKSPACE_STATUS
            ), "workspace was not initialized"

            _send(
                bus,
                InterfaceEndpoint.PortDataType.SESSION_CREATE,
                SessionCreate(session_config={"agent_area": "general"}),
            )
            assert collector.wait_for_type(
                InterfaceEndpoint.PortDataType.SESSION_STATUS
            ), "session was not created"
            session_id = collector.find_session_id()
            context = orchestrator.context
            assert context is not None and not hasattr(context, "runtime")
            session = context.session_service.get_session(session_id)
            main_runtime = context.runtime_registry.get(session.main_runtime_id)
            assert main_runtime is not None
            assert isinstance(main_runtime.module, AgentRuntimeModule)
            assert main_runtime.module.engine is not None

            _send(
                bus,
                InterfaceEndpoint.PortDataType.RUN_MESSAGE,
                RunMessage(content="hello"),
                session_id,
            )
            assert gateway.wait_until_in_model_call(), "run worker never reached the model call"
            assert collector.wait_for_type(
                InterfaceEndpoint.PortDataType.AGENT_INFERENCE
            ), "run never started inference"

            # 1. Instruction: a second message is queued on the active runtime.
            instruction_request = _send(
                bus,
                InterfaceEndpoint.PortDataType.RUN_MESSAGE,
                RunMessage(content="again"),
                session_id,
            )
            assert collector.wait_for_instruction_status("queued"), (
                "expected the second message to be queued as an instruction"
            )
            instruction_types = collector.request_types(instruction_request.signature)
            assert instruction_types.index(
                InterfaceEndpoint.PortDataType.ACCEPTED
            ) < instruction_types.index(
                InterfaceEndpoint.PortDataType.AGENT_INSTRUCTION
            ), "instruction lifecycle was emitted before its accepted handshake"
            print("instruction queue: ok")

            # 2. Parallel: a status check is answered while the run is active.
            _send(bus, InterfaceEndpoint.PortDataType.ORCHESTRATOR_STATUS_REQUEST, Empty())
            assert collector.wait_for_type(
                InterfaceEndpoint.PortDataType.ORCHESTRATOR_STATUS
            ), "status check blocked by active run"
            print("parallel status check: ok")

            # 3. Interrupt: RUN_STOP on the emergency plane cancels the active run.
            # Wait for the stop to be acknowledged (token cancelled) before releasing
            # the model call, so the run reliably unwinds at its next checkpoint.
            _send(bus, InterfaceEndpoint.PortDataType.RUN_STOP, Empty(), session_id)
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
