"""Verify delegated work uses a one-shot orchestrator-owned subagent runtime."""

from __future__ import annotations

import sys
import tempfile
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
    RunMessage,
    RuntimeCancelRequest,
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
from aiix.runtime.runtime_modules import AgentRuntimeModule, SubagentRuntimeModule  # noqa: E402


class BlockingSubagentGateway:
    """Pause one subagent inference so parent cancellation can be verified."""

    def __init__(self) -> None:
        self.inner = MockModelGateway()
        self.entered = threading.Event()
        self.release = threading.Event()

    def complete_context(self, context):
        tool_names = {tool.name for tool in context.tools}
        if tool_names == {
            "apply_patch",
            "shell_command",
            "shell_job_cancel",
            "shell_job_read",
            "shell_job_status",
            "shell_job_wait",
            "yield_control",
        } and not self.release.is_set():
            self.entered.set()
            self.release.wait(timeout=10.0)
        return self.inner.complete_context(context)


def _send(bus, data_type, payload, session_id=None) -> str:
    signature = new_message_id("sig")
    bus.submit(
        build_workflow_package(
            OrchestratorEndpoint.PortDataType(data_type.value),
            payload,
            source=Source.FRONTEND,
            signature=signature,
            session_id=session_id,
        )
    )
    return signature


def _collect_until(inbox, predicate, timeout: float = 10.0) -> list[PortPackage]:
    events: list[PortPackage] = []
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        item = inbox.poll(timeout=0.1)
        if isinstance(item, PortPackage):
            events.append(item)
            if predicate(item):
                return events
    raise AssertionError("Timed out waiting for an orchestration event.")


def main() -> int:
    with tempfile.TemporaryDirectory() as temp_dir:
        orchestrator, bus = build_orchestrator(model_gateway=MockModelGateway())
        # Outbound traffic is addressed to an attached frontend, so the test has to be
        # one: without a port there is nobody to publish to and nothing to observe.
        inbox = InterfaceInbox()
        orchestrator.attach_interface(inbox.deliver)
        loop = threading.Thread(target=orchestrator.run_forever, daemon=True)
        loop.start()
        try:
            _send(bus, InterfaceEndpoint.PortDataType.WORKSPACE_INIT, WorkspaceInit(path=temp_dir))
            _collect_until(inbox, lambda event: event.data_type is InterfaceEndpoint.PortDataType.WORKSPACE_STATUS)

            _send(
                bus,
                InterfaceEndpoint.PortDataType.SESSION_CREATE,
                SessionCreate(session_config={"agent_area": "general"}),
            )
            created = _collect_until(inbox,
                lambda event: event.data_type is InterfaceEndpoint.PortDataType.SESSION_STATUS,
            )
            session_id = next(
                event.session_id
                for event in created
                if event.data_type is InterfaceEndpoint.PortDataType.ACCEPTED and event.session_id
            )

            _send(
                bus,
                InterfaceEndpoint.PortDataType.RUN_MESSAGE,
                RunMessage(content="run subagent demo"),
                session_id,
            )
            events = _collect_until(inbox,
                lambda event: (
                    event.data_type is InterfaceEndpoint.PortDataType.RUN_RESPONSE
                    and getattr(event.payload, "mode", None) == "final"
                ),
                timeout=15.0,
            )
            started = next(
                event for event in events if event.data_type is InterfaceEndpoint.PortDataType.SUBAGENT_STARTED
            )
            completed = next(
                event for event in events if event.data_type is InterfaceEndpoint.PortDataType.SUBAGENT_COMPLETED
            )
            runtime_id = started.payload.subagent_runtime_id
            assert runtime_id
            assert completed.payload.subagent_runtime_id == runtime_id

            context = orchestrator.context
            assert context is not None
            session = context.session_service.get_session(session_id)
            record = context.storage.runtimes.load(runtime_id)
            assert record is not None
            assert record.runtime_kind == "subagent"
            assert record.status == "lost" and record.summary_status == "finished"
            assert record.parent_runtime_id == session.main_runtime_id
            assert record.signature
            assert runtime_id in session.runtime_ids
            assert context.runtime_registry.get(runtime_id) is None
            assert not ({"result", "error"} & record.to_dict().keys())
        finally:
            bus.close_input()
            loop.join(timeout=5.0)

    with tempfile.TemporaryDirectory() as temp_dir:
        gateway = BlockingSubagentGateway()
        orchestrator, bus = build_orchestrator(model_gateway=gateway)
        # Outbound traffic is addressed to an attached frontend, so the test has to be
        # one: without a port there is nobody to publish to and nothing to observe.
        inbox = InterfaceInbox()
        orchestrator.attach_interface(inbox.deliver)
        loop = threading.Thread(target=orchestrator.run_forever, daemon=True)
        loop.start()
        try:
            _send(bus, InterfaceEndpoint.PortDataType.WORKSPACE_INIT, WorkspaceInit(path=temp_dir))
            _collect_until(inbox, lambda event: event.data_type is InterfaceEndpoint.PortDataType.WORKSPACE_STATUS)
            _send(
                bus,
                InterfaceEndpoint.PortDataType.SESSION_CREATE,
                SessionCreate(session_config={"agent_area": "general"}),
            )
            created = _collect_until(inbox,
                lambda event: event.data_type is InterfaceEndpoint.PortDataType.SESSION_STATUS,
            )
            session_id = next(
                event.session_id
                for event in created
                if event.data_type is InterfaceEndpoint.PortDataType.ACCEPTED and event.session_id
            )
            _send(
                bus,
                InterfaceEndpoint.PortDataType.RUN_MESSAGE,
                RunMessage(content="run subagent demo"),
                session_id,
            )
            started_events = _collect_until(inbox,
                lambda event: event.data_type is InterfaceEndpoint.PortDataType.SUBAGENT_STARTED,
            )
            started = next(
                event
                for event in started_events
                if event.data_type is InterfaceEndpoint.PortDataType.SUBAGENT_STARTED
            )
            runtime_id = started.payload.subagent_runtime_id
            assert gateway.entered.wait(timeout=5.0)
            context = orchestrator.context
            assert context is not None
            session = context.session_service.get_session(session_id)
            main_runtime = context.runtime_registry.get(session.main_runtime_id)
            subagent_runtime = context.runtime_registry.get(runtime_id)
            assert main_runtime is not None and subagent_runtime is not None
            assert isinstance(main_runtime.module, AgentRuntimeModule)
            assert isinstance(subagent_runtime.module, SubagentRuntimeModule)
            assert main_runtime.module.engine is not subagent_runtime.module.engine

            stop_signature = _send(
                bus,
                InterfaceEndpoint.PortDataType.RUNTIME_CANCEL,
                RuntimeCancelRequest(
                    runtime_id=runtime_id,
                    reason="test cancellation",
                    terminate=True,
                ),
                session_id,
            )
            _collect_until(inbox,
                lambda event: (
                    event.signature == stop_signature
                    and event.data_type is InterfaceEndpoint.PortDataType.ACCEPTED
                ),
            )
            gateway.release.set()
            terminal = _collect_until(inbox,
                lambda event: (
                    event.data_type is InterfaceEndpoint.PortDataType.RUN_RESPONSE
                    and getattr(event.payload, "mode", None) == "final"
                ),
                timeout=15.0,
            )
            assert any(
                event.data_type is InterfaceEndpoint.PortDataType.SUBAGENT_FAILED for event in terminal
            ), [event.data_type.value for event in terminal]
            record = context.storage.runtimes.load(runtime_id)
            assert record is not None and record.status == "lost"
            # Cancelled with terminate=True: the orchestrator asked for this end.
            assert record.summary_status == "terminated", record
            assert context.runtime_registry.get(runtime_id) is None
            assert not subagent_runtime.module.engine.started
            assert main_runtime.module.engine.started
        finally:
            gateway.release.set()
            bus.close_input()
            loop.join(timeout=5.0)

    print("one-shot subagent runtime + cancellation checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
