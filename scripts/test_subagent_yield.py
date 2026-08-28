"""Verify detached jobs stay with a subagent until its explicit durable yield."""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from aiix.bootstrap import build_orchestrator  # noqa: E402
from aiix.domain.protocol import new_message_id  # noqa: E402
from aiix.orchestration.event_contract import (  # noqa: E402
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
from aiix.runtime.model_gateway import ModelResponse, RequestedToolCall  # noqa: E402
from aiix_interface import InterfaceInbox  # noqa: E402


class YieldGateway:
    """Drive one subagent through job start, explicit yield, and parent wake."""

    def complete_context(self, context):
        tool_names = {tool.name for tool in context.tools}
        if "yield_control" in tool_names:
            shell_results = [
                message
                for message in context.messages
                if message.kind == "tool_result" and message.name == "shell_command"
            ]
            if not shell_results:
                command = (
                    f'"{sys.executable}" -c "import time; time.sleep(1.0); '
                    "print('HANDED_OFF_JOB_DONE')\""
                )
                return ModelResponse(
                    content="Starting work that can continue under the parent.",
                    tool_calls=[
                        RequestedToolCall(
                            id="subagent_job",
                            name="shell_command",
                            arguments={"command": command, "mode": "job"},
                        )
                    ],
                )
            yield_results = [
                message
                for message in context.messages
                if message.kind == "tool_result" and message.name == "yield_control"
            ]
            if yield_results:
                raise AssertionError("A yielded subagent must not infer again.")
            shell_payload = json.loads(shell_results[-1].content)
            signature = str(shell_payload["output"]["signature"])
            return ModelResponse(
                content="The detached job is running; handing it to the parent.",
                tool_calls=[
                    RequestedToolCall(
                        id="explicit_yield",
                        name="yield_control",
                        arguments={
                            "summary": "Detached verification continues in the parent.",
                            "handoff_job_signatures": [signature],
                        },
                    )
                ],
            )

        completions = [
            message
            for message in context.messages
            if message.origin == "tool"
            and "Detached shell job completion" in message.content
        ]
        if completions:
            assert "HANDED_OFF_JOB_DONE" in completions[-1].content
            return ModelResponse(content="Parent received the handed-off job completion.")
        yielded = [
            message
            for message in context.messages
            if message.origin == "subagent" and '"result": "yielded"' in message.content
        ]
        if yielded:
            return ModelResponse(content="Subagent yielded without failing.")
        return ModelResponse(
            content="Delegating the detached job.",
            tool_calls=[
                RequestedToolCall(
                    id="delegate_yield_test",
                    name="start_subagent",
                    arguments={
                        "area": "software_engineering",
                        "task_name": "yield a detached job",
                        "task": "Start the detached verification job, then yield it to me.",
                    },
                )
            ],
        )


class OwnedJobGateway:
    """Keep a detached job with the child and finish from its completion update."""

    def __init__(self) -> None:
        self.subagent_calls = 0

    def complete_context(self, context):
        tool_names = {tool.name for tool in context.tools}
        if "yield_control" in tool_names:
            self.subagent_calls += 1
            completions = [
                message
                for message in context.messages
                if message.origin == "tool"
                and "Detached shell job completion" in message.content
            ]
            if completions:
                assert "SUBAGENT_OWNED_JOB_DONE" in completions[-1].content
                return ModelResponse(
                    content=(
                        "RESULT:\nThe subagent received its own detached job result.\n\n"
                        "CONFIDENCE: 1.0"
                    )
                )
            shell_results = [
                message
                for message in context.messages
                if message.kind == "tool_result" and message.name == "shell_command"
            ]
            if not shell_results:
                command = (
                    f'"{sys.executable}" -c "import time; time.sleep(0.4); '
                    "print('SUBAGENT_OWNED_JOB_DONE')\""
                )
                return ModelResponse(
                    content="Starting a detached job and retaining ownership.",
                    tool_calls=[
                        RequestedToolCall(
                            id="owned_job",
                            name="shell_command",
                            arguments={"command": command, "mode": "job"},
                        )
                    ],
                )
            shell_payload = json.loads(shell_results[-1].content)
            signature = str(shell_payload["output"]["signature"])
            return ModelResponse(
                content="Waiting for my detached job.",
                tool_calls=[
                    RequestedToolCall(
                        id="wait_owned_job",
                        name="shell_job_wait",
                        arguments={"signature": signature, "wait_seconds": 2},
                    )
                ],
            )

        subagent_results = [
            message for message in context.messages if message.origin == "subagent"
        ]
        if subagent_results:
            return ModelResponse(content="Parent received the normal child result.")
        return ModelResponse(
            content="Delegating child-owned detached work.",
            tool_calls=[
                RequestedToolCall(
                    id="delegate_owned_job",
                    name="start_subagent",
                    arguments={
                        "area": "software_engineering",
                        "task_name": "retain detached job",
                        "task": "Start the job, keep ownership, and report its result.",
                    },
                )
            ],
        )


def _submit(bus, data_type, payload, session_id=None) -> str:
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


def _wait(inbox, predicate, timeout: float = 15.0) -> list[PortPackage]:
    events: list[PortPackage] = []
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        item = inbox.poll(timeout=0.1)
        if isinstance(item, PortPackage):
            events.append(item)
            if predicate(item):
                return events
    raise AssertionError("Timed out waiting for explicit subagent yield.")


def main() -> int:
    with tempfile.TemporaryDirectory() as temp_dir:
        orchestrator, bus = build_orchestrator(model_gateway=YieldGateway())
        inbox = InterfaceInbox()
        orchestrator.attach_interface(inbox.deliver)
        loop = threading.Thread(target=orchestrator.run_forever, daemon=True)
        loop.start()
        try:
            _submit(
                bus,
                InterfaceEndpoint.PortDataType.WORKSPACE_INIT,
                WorkspaceInit(path=temp_dir),
            )
            _wait(
                inbox,
                lambda event: event.data_type
                is InterfaceEndpoint.PortDataType.WORKSPACE_STATUS,
            )
            _submit(
                bus,
                InterfaceEndpoint.PortDataType.SESSION_CREATE,
                SessionCreate(session_config={"agent_area": "general"}),
            )
            created = _wait(
                inbox,
                lambda event: event.data_type
                is InterfaceEndpoint.PortDataType.SESSION_STATUS,
            )
            session_id = next(
                event.session_id
                for event in created
                if event.data_type is InterfaceEndpoint.PortDataType.ACCEPTED
                and event.session_id
            )
            _submit(
                bus,
                InterfaceEndpoint.PortDataType.RUN_MESSAGE,
                RunMessage(content="test explicit subagent yield"),
                session_id,
            )
            yielded_events = _wait(
                inbox,
                lambda event: event.data_type
                is InterfaceEndpoint.PortDataType.SUBAGENT_YIELDED,
            )
            yielded = next(
                event
                for event in yielded_events
                if event.data_type is InterfaceEndpoint.PortDataType.SUBAGENT_YIELDED
            )
            assert yielded.payload.handoff_job_signatures
            assert not any(
                event.data_type is InterfaceEndpoint.PortDataType.SUBAGENT_FAILED
                for event in yielded_events
            )
            job_signature = yielded.payload.handoff_job_signatures[0]
            assert not any(
                event.data_type is InterfaceEndpoint.PortDataType.TOOL_COMPLETED
                and getattr(event.payload, "signature", None) == job_signature
                for event in yielded_events
            ), "subagent detached job was rendered as foreground success"
            context = orchestrator.context
            assert context is not None
            session = context.session_service.get_session(session_id)
            handoff_path = (
                context.shell_execution.store.job_dir(job_signature)
                / "handoff.json"
            )
            handoff = json.loads(handoff_path.read_text(encoding="utf-8"))
            assert handoff["target_runtime_id"] == session.main_runtime_id

            completed_events = _wait(
                inbox,
                lambda event: event.data_type
                is InterfaceEndpoint.PortDataType.SHELL_JOB_COMPLETED,
            )
            completed = next(
                event
                for event in completed_events
                if event.data_type is InterfaceEndpoint.PortDataType.SHELL_JOB_COMPLETED
            )
            assert completed.payload.signature == job_signature
            _wait(
                inbox,
                lambda event: (
                    event.data_type is InterfaceEndpoint.PortDataType.RUN_RESPONSE
                    and getattr(event.payload, "content", "")
                    == "Parent received the handed-off job completion."
                ),
            )
            session = context.session_service.get_session(session_id)
            main_messages = session.agents[session.main_runtime_id].messages
            child_messages = session.agents[yielded.payload.subagent_runtime_id].messages
            assert any("HANDED_OFF_JOB_DONE" in message.content for message in main_messages)
            assert not any("HANDED_OFF_JOB_DONE" in message.content for message in child_messages)
        finally:
            bus.close_input()
            loop.join(timeout=5.0)

    with tempfile.TemporaryDirectory() as temp_dir:
        gateway = OwnedJobGateway()
        orchestrator, bus = build_orchestrator(model_gateway=gateway)
        inbox = InterfaceInbox()
        orchestrator.attach_interface(inbox.deliver)
        loop = threading.Thread(target=orchestrator.run_forever, daemon=True)
        loop.start()
        try:
            _submit(
                bus,
                InterfaceEndpoint.PortDataType.WORKSPACE_INIT,
                WorkspaceInit(path=temp_dir),
            )
            _wait(
                inbox,
                lambda event: event.data_type
                is InterfaceEndpoint.PortDataType.WORKSPACE_STATUS,
            )
            _submit(
                bus,
                InterfaceEndpoint.PortDataType.SESSION_CREATE,
                SessionCreate(session_config={"agent_area": "general"}),
            )
            created = _wait(
                inbox,
                lambda event: event.data_type
                is InterfaceEndpoint.PortDataType.SESSION_STATUS,
            )
            session_id = next(
                event.session_id
                for event in created
                if event.data_type is InterfaceEndpoint.PortDataType.ACCEPTED
                and event.session_id
            )
            _submit(
                bus,
                InterfaceEndpoint.PortDataType.RUN_MESSAGE,
                RunMessage(content="test child-owned detached job"),
                session_id,
            )
            terminal = _wait(
                inbox,
                lambda event: event.data_type
                is InterfaceEndpoint.PortDataType.SUBAGENT_COMPLETED,
            )
            assert any(
                event.data_type is InterfaceEndpoint.PortDataType.SHELL_JOB_COMPLETED
                for event in terminal
            )
            assert not any(
                event.data_type
                in {
                    InterfaceEndpoint.PortDataType.SUBAGENT_YIELDED,
                    InterfaceEndpoint.PortDataType.SUBAGENT_FAILED,
                }
                for event in terminal
            )
            assert gateway.subagent_calls >= 3
            context = orchestrator.context
            assert context is not None
            session = context.session_service.get_session(session_id)
            child = next(
                agent
                for runtime_id, agent in session.agents.items()
                if runtime_id != session.main_runtime_id
            )
            assert any(
                "SUBAGENT_OWNED_JOB_DONE" in message.content
                for message in child.messages
            )
        finally:
            bus.close_input()
            loop.join(timeout=5.0)

    print("subagent-owned completion + explicit durable handoff checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
