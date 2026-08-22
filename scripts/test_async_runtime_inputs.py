"""Verify background starts yield and completions resume the session agent."""

from __future__ import annotations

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


class AsyncJobGateway:
    """Start one detached command, then answer only after its runtime input."""

    def __init__(self) -> None:
        self.calls = 0

    def complete_context(self, context):
        self.calls += 1
        completions = [
            message
            for message in context.messages
            if message.origin == "tool"
            and message.kind == "message"
            and "Detached shell job completion" in message.content
        ]
        if completions:
            assert "ASYNC_JOB_DONE" in completions[-1].content
            return ModelResponse(content="Observed the asynchronous shell-job completion.")

        command = (
            f'"{sys.executable}" -c "import time; time.sleep(0.4); '
            "print('ASYNC_JOB_DONE')\""
        )
        return ModelResponse(
            content="Starting the background command.",
            tool_calls=[
                RequestedToolCall(
                    id="sig_async_job",
                    name="shell_command",
                    arguments={"command": command, "mode": "job"},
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
    raise AssertionError("Timed out waiting for asynchronous runtime input.")


def main() -> int:
    with tempfile.TemporaryDirectory() as temp_dir:
        gateway = AsyncJobGateway()
        orchestrator, bus = build_orchestrator(model_gateway=gateway)
        # Outbound traffic is addressed to an attached frontend, so the test has to be
        # one: without a port there is nobody to publish to and nothing to observe.
        inbox = InterfaceInbox()
        orchestrator.attach_interface(inbox.deliver)
        loop = threading.Thread(target=orchestrator.run_forever, daemon=True)
        loop.start()
        try:
            _submit(bus, InterfaceEndpoint.PortDataType.WORKSPACE_INIT, WorkspaceInit(path=temp_dir))
            _wait(inbox, lambda event: event.data_type is InterfaceEndpoint.PortDataType.WORKSPACE_STATUS)
            _submit(
                bus,
                InterfaceEndpoint.PortDataType.SESSION_CREATE,
                SessionCreate(session_config={"agent_category": "general_assistant"}),
            )
            created = _wait(inbox, lambda event: event.data_type is InterfaceEndpoint.PortDataType.SESSION_STATUS)
            session_id = next(
                event.session_id
                for event in created
                if event.data_type is InterfaceEndpoint.PortDataType.ACCEPTED and event.session_id
            )

            original_signature = _submit(
                bus,
                InterfaceEndpoint.PortDataType.RUN_MESSAGE,
                RunMessage(content="run async job demo"),
                session_id,
            )
            started_events = _wait(inbox,
                lambda event: (
                    event.signature == original_signature
                    and event.data_type is InterfaceEndpoint.PortDataType.RUN_RESPONSE
                    and event.payload.mode == "yielded"
                ),
            )
            job_started_index, job_started = next(
                (index, event)
                for index, event in enumerate(started_events)
                if event.data_type is InterfaceEndpoint.PortDataType.SHELL_JOB_STARTED
            )
            job_signature = job_started.payload.signature
            assert job_signature.startswith("sig_tool_")
            yielded_index = next(
                index
                for index, event in enumerate(started_events)
                if event.data_type is InterfaceEndpoint.PortDataType.RUN_RESPONSE
                and event.payload.mode == "yielded"
            )
            assert job_started_index < yielded_index
            assert not any(
                event.data_type is InterfaceEndpoint.PortDataType.TOOL_COMPLETED
                and getattr(event.payload, "signature", None) == job_signature
                for event in started_events
            ), "detached job was presented as a successful foreground command"
            assert gateway.calls == 1, "job start incorrectly triggered immediate inference"

            final_events = _wait(inbox,
                lambda event: (
                    event.data_type is InterfaceEndpoint.PortDataType.RUN_RESPONSE
                    and event.payload.mode == "final"
                ),
            )
            final = next(
                event
                for event in final_events
                if event.data_type is InterfaceEndpoint.PortDataType.RUN_RESPONSE
            )
            assert final.signature != original_signature
            assert final.payload.content == "Observed the asynchronous shell-job completion."
            job_done = next(
                event
                for event in final_events
                if event.data_type
                is InterfaceEndpoint.PortDataType.SHELL_JOB_COMPLETED
            )
            assert job_done.payload.signature == job_signature
            assert gateway.calls == 2

            context = orchestrator.context
            assert context is not None
            session = context.session_service.get_session(session_id)
            messages = session.agents[session.main_runtime_id].messages
            # Six, not five: the shared job manager reports the start as a
            # non-final update before the tool acknowledgement and the completion.
            # It is a STATUS_UPDATE, so it lands in the transcript without costing an
            # inference -- `gateway.calls == 2` above is what pins that down.
            assert [message.role for message in messages[-6:]] == [
                "user",
                "agent",
                "user",
                "user",
                "user",
                "agent",
            ]
            assert [message.origin for message in messages[-6:]] == [
                "user",
                "agent",
                "tool",
                "tool",
                "tool",
                "agent",
            ]
            started = next(
                message
                for message in messages
                if "detached_shell_job_started" in message.content
            )
            assert started.origin == "tool"
            completion = next(
                message
                for message in messages
                if message.origin == "tool"
                and message.kind == "message"
                and "Detached shell job completion" in message.content
            )
            assert "ASYNC_JOB_DONE" in completion.content

            # The acknowledgement left the request open; the completion closed it.
            # Without that, an agent would sit waiting on work that already finished
            # and nothing could tell that background work had been orphaned.
            main_runtime = context.runtime_registry.get(session.main_runtime_id)
            assert main_runtime is not None
            assert main_runtime.check_status().pending_requests == 0
        finally:
            bus.close_input()
            loop.join(timeout=5.0)

    print("asynchronous shell-job input checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
