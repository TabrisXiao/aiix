"""Inspect and verify subagent context isolation against the mock backend.

This test drives the runtime in-process with a recording model gateway so it can
show exactly what the major agent's model sees versus what the subagent's model
sees. It then asserts the core isolation guarantee: the subagent's detailed tool
"churn" stays in the subagent context and never reaches the major conversation.

Run it with:

    python scripts/test_subagent_context.py
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from aiix.bootstrap import build_orchestrator  # noqa: E402
from aiix.domain.models import MessageRecord  # noqa: E402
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
from aiix.runtime.mock_gateway import MockModelGateway  # noqa: E402
from aiix.runtime.model_gateway import projected_gateway_inputs  # noqa: E402
from aiix_interface import InterfaceInbox  # noqa: E402

# The churn marker the subagent's shell scans emit, and a marker from the
# summary that is allowed to cross back into the major context.
CHURN_MARKER = "SUBAGENT_SCAN"
SUMMARY_MARKER = "ShellCommandPolicy"
CRITICAL_STEP_MARKER = "Hypothesis:"
TASK_NAME = "inspect shell command policy"


def _start_orchestrated_application(workspace: Path, gateway):
    """Initialize the production runtime route for this context test."""

    orchestrator, bus = build_orchestrator(model_gateway=gateway)
    # Replies are addressed to an attached frontend, so this test is one.
    inbox = InterfaceInbox()
    orchestrator.attach_interface(inbox.deliver)
    loop = threading.Thread(target=orchestrator.run_forever, daemon=True)
    loop.start()
    signature = new_message_id("sig")
    bus.submit(
        build_workflow_package(
            OrchestratorEndpoint.PortDataType.WORKSPACE_INIT,
            WorkspaceInit(path=str(workspace)),
            source=Source.FRONTEND,
            signature=signature,
        )
    )
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline:
        package = inbox.poll(timeout=0.1)
        if (
            isinstance(package, PortPackage)
            and package.data_type is InterfaceEndpoint.PortDataType.WORKSPACE_STATUS
        ):
            if orchestrator.context is None:
                raise RuntimeError("Workspace initialization returned no context.")
            return orchestrator.context, bus, inbox, loop
    raise RuntimeError("Timed out initializing the orchestrated application.")


def _create_orchestrated_session(app, bus, inbox):
    """Create a session through the contract so its runtimes are registered."""

    signature = new_message_id("sig")
    bus.submit(
        build_workflow_package(
            OrchestratorEndpoint.PortDataType.SESSION_CREATE,
            SessionCreate(
                session_config={"agent_area": "general"}
            ),
            source=Source.FRONTEND,
            signature=signature,
        )
    )
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline:
        package = inbox.poll(timeout=0.1)
        if (
            isinstance(package, PortPackage)
            and package.signature == signature
            and package.data_type is InterfaceEndpoint.PortDataType.ACCEPTED
            and package.session_id
        ):
            return app.session_service.get_session(package.session_id)
    raise RuntimeError("Timed out creating the orchestrated session.")


@dataclass
class RecordedCall:
    """One recorded model call, tagged by which agent issued it."""

    role: str
    system_prompt: str
    messages: list[dict[str, object]]
    tool_names: list[str]

    def context_text(self) -> str:
        """Return all message content joined, for substring assertions."""

        return "\n".join(str(message["content"]) for message in self.messages)


@dataclass
class RecordingModelGateway:
    """Wrap a gateway and record every model call for later inspection."""

    inner: object
    calls: list[RecordedCall] = field(default_factory=list)

    def _record(self, system_prompt, messages, tools) -> None:
        tool_names = [getattr(tool, "name", "?") for tool in tools]
        role = "other"
        if "start_subagent" in tool_names:
            role = "major"
        elif system_prompt and "CRITICAL STEPS:" in system_prompt:
            role = "subagent"
        self.calls.append(
            RecordedCall(
                role=role,
                system_prompt=system_prompt or "",
                messages=[
                    {
                        "role": message.role,
                        "content": message.content,
                        "tool_calls": [call.name for call in message.tool_calls],
                    }
                    for message in messages
                ],
                tool_names=tool_names,
            )
        )

    def complete_for_session(self, session_config, messages, tools, system_prompt=None):
        self._record(system_prompt, messages, tools)
        return self.inner.complete_for_session(
            session_config=session_config,
            messages=messages,
            tools=tools,
            system_prompt=system_prompt,
        )

    def complete_context(self, context):
        messages, tools, system_prompt = projected_gateway_inputs(context)
        self._record(system_prompt, messages, tools)
        return self.inner.complete_context(context)

    def complete(self, messages, tools, system_prompt=None, model=None, secret_name=None):
        self._record(system_prompt, messages, tools)
        return self.inner.complete(
            messages=messages,
            tools=tools,
            system_prompt=system_prompt,
            model=model,
            secret_name=secret_name,
        )


def _run_orchestrated_turn(bus, inbox, session_id: str, content: str) -> str:
    """Submit one turn through its session RuntimeObject and return final text."""

    signature = new_message_id("sig")
    bus.submit(
        build_workflow_package(
            OrchestratorEndpoint.PortDataType.RUN_MESSAGE,
            RunMessage(content=content),
            source=Source.FRONTEND,
            signature=signature,
            session_id=session_id,
        )
    )
    deadline = time.monotonic() + 15.0
    yielded = False
    while time.monotonic() < deadline:
        package = inbox.poll(timeout=0.1)
        if (
            isinstance(package, PortPackage)
            and package.session_id == session_id
            and package.data_type is InterfaceEndpoint.PortDataType.RUN_RESPONSE
        ):
            if package.signature == signature and package.payload.mode == "yielded":
                yielded = True
                continue
            if package.signature != signature and not yielded:
                continue
            return str(package.payload.content)
    raise RuntimeError("Timed out waiting for the orchestrated agent response.")


def _print_context(title: str, call: RecordedCall) -> None:
    """Pretty-print one recorded model context."""

    print(f"\n=== {title} ({call.role}) ===")
    print(f"tools: {call.tool_names}")
    print(f"system_prompt (first 160 chars): {call.system_prompt[:160]!r}")
    print("messages:")
    for message in call.messages:
        content = str(message["content"]).replace("\n", " ")
        if len(content) > 160:
            content = content[:157] + "..."
        suffix = f"  tool_calls={message['tool_calls']}" if message["tool_calls"] else ""
        print(f"  - [{message['role']}] {content}{suffix}")


def main() -> int:
    """Run the delegation scenario and assert context isolation."""

    stored_message = MessageRecord.from_dict(
        {
            "sys": {"info_id": "info_test", "parent_id": None},
            "role": "agent",
            "origin": "agent",
            "kind": "message",
            "content": "Stored final answer.",
            "created_at": "2026-01-01T00:00:00Z",
        }
    )
    if (
        stored_message.sys.info_id != "info_test"
        or stored_message.name is not None
        or stored_message.tool_calls
    ):
            raise RuntimeError("Message defaults were not restored safely.")

    with tempfile.TemporaryDirectory() as temp_dir:
        os.environ["AIIX_MODEL_BACKEND"] = "mock"
        recorder = RecordingModelGateway(inner=MockModelGateway())
        app, bus, inbox, loop = _start_orchestrated_application(Path(temp_dir), recorder)

        session = _create_orchestrated_session(app, bus, inbox)
        from modules.memory.records import BehaviorMemory, SystemMemory, KeyInfoMemory

        memory = app.module_manager._loaded["memory"].instance
        assert memory.store.claim(session.session_id)
        memory.store.register(session.session_id, SystemMemory("Local inspection", "scope-marker", memory.store.scope))
        memory.store.register(session.session_id, KeyInfoMemory("Shell command policy task-marker"))
        memory.store.register(session.session_id, BehaviorMemory("user-preference-marker"))
        print(f"session: {session.session_id}")
        main_agent = session.agents[session.main_runtime_id]
        print(f"major working area: {main_agent.config['agent_area']}\n")

        response_text = _run_orchestrated_turn(
            bus,
            inbox,
            session.session_id,
            "run subagent demo",
        )
        print(f"\nfinal assistant reply:\n  {response_text}")

        major_calls = [call for call in recorder.calls if call.role == "major"]
        subagent_calls = [call for call in recorder.calls if call.role == "subagent"]

        if not major_calls:
            raise RuntimeError("No major-agent model calls were recorded.")
        if not subagent_calls:
            raise RuntimeError("No subagent model calls were recorded; delegation did not happen.")

        final_major = major_calls[-1]
        final_subagent = subagent_calls[-1]
        _print_context("MAJOR AGENT final model context", final_major)
        _print_context("SUBAGENT final model context", final_subagent)

        stored = app.session_service.list_messages(session.session_id)
        print("\n=== MAJOR session stored messages ===")
        for message in stored:
            content = message.content.replace("\n", " ")
            if len(content) > 160:
                content = content[:157] + "..."
            print(f"  - [{message.role}] {content}")

        persisted_after_delegation = app.session_service.get_session(session.session_id)
        nested_runtime_ids = set(persisted_after_delegation.agents) - {
            persisted_after_delegation.main_runtime_id
        }
        if len(nested_runtime_ids) != 1:
            raise RuntimeError(
                "Expected exactly one nested subagent, found "
                f"{sorted(nested_runtime_ids)}."
            )
        subagent_runtime_id = next(iter(nested_runtime_ids))
        stored_subagent = app.session_service.list_messages(
            session.session_id,
            subagent_runtime_id,
        )

        # Drive a later turn through the normal storage-backed context builder.
        # Its first model call must still contain the prior compact delegate
        # result, proving the summary crossed the persistence boundary.
        # RUN_RESPONSE is emitted just before RuntimeObject releases its worker;
        # wait for that safe checkpoint so this input starts a new turn instead
        # of correctly becoming an instruction for the tail of the prior turn.
        main_runtime = app.runtime_registry.get(session.main_runtime_id)
        idle_deadline = time.monotonic() + 5.0
        while (
            main_runtime is not None
            and main_runtime.check_status().active_operations
            and time.monotonic() < idle_deadline
        ):
            time.sleep(0.01)
        assert main_runtime is not None
        assert main_runtime.check_status().active_operations == 0
        prior_call_count = len(recorder.calls)
        _run_orchestrated_turn(
            bus,
            inbox,
            session.session_id,
            "follow-up after delegation",
        )
        follow_up_calls = recorder.calls[prior_call_count:]
        follow_up_major = next(
            (call for call in follow_up_calls if call.role == "major"),
            None,
        )

        # --- Assertions: the isolation guarantee ---
        major_context = "\n".join(call.context_text() for call in major_calls)
        subagent_context = "\n".join(call.context_text() for call in subagent_calls)
        stored_text = "\n".join(message.content for message in stored)
        stored_subagent_text = "\n".join(
            message.content for message in stored_subagent
        )

        failures: list[str] = []
        job_tools = {
            "shell_job_cancel",
            "shell_job_read",
            "shell_job_status",
            "shell_job_wait",
        }
        # Topic tools reach the main agent only. A subagent is already an isolated
        # context whose compact completion is the only thing that crosses back, so
        # topic structure inside one would describe nothing.
        topic_tools = {"context_expand", "topic_close", "topic_return"}
        # Memory tools likewise reach only the main agent.
        memory_tools = {"memory_register", "memory_search", "recall_context"}
        if any(
            set(call.tool_names)
            != {
                "start_subagent",
                "aiix_guide",
                *job_tools,
                *topic_tools,
                *memory_tools,
            }
            for call in major_calls
        ):
            failures.append("major agent received the wrong tool surface")
        if any(
            set(call.tool_names)
            != {"apply_patch", "shell_command", "yield_control", *job_tools}
            for call in subagent_calls
        ):
            failures.append("coding subagent received the wrong tool surface")
        assert "user-preference-marker" not in subagent_context
        assert all("scope-marker" in call.system_prompt and "task-marker" in call.system_prompt
                   and "LESSONS:" in call.system_prompt for call in subagent_calls)
        assert len({call.system_prompt for call in subagent_calls}) == 1
        assert subagent_runtime_id not in memory.children
        assert "snapshot" in persisted_after_delegation.agents[
            subagent_runtime_id
        ].context_graph.focus_node().attachments.modules["memory"]
        if CHURN_MARKER in major_context:
            failures.append("major context leaked subagent search churn (CHURN_MARKER present)")
        if CHURN_MARKER not in subagent_context:
            failures.append("subagent context did not contain the search churn it produced")
        if SUMMARY_MARKER not in final_major.context_text():
            failures.append("major final context is missing the subagent result")
        if CHURN_MARKER in stored_text:
            failures.append("stored major messages leaked subagent search churn")
        if [message.role for message in stored] != [
            "system",
            "user",
            "agent",
            "user",
            "user",
            "agent",
        ]:
            failures.append("stored major messages are missing the delegate tool turn")
        delegate_request = next(
            (message for message in stored if message.tool_calls),
            None,
        )
        if (
            delegate_request is None
            or len(delegate_request.tool_calls) != 1
            or delegate_request.tool_calls[0].get("name") != "start_subagent"
        ):
            failures.append("stored major assistant message is missing the delegate request")
        elif (
            delegate_request.tool_calls[0].get("arguments", {}).get("task_name")
            != TASK_NAME
        ):
            failures.append("stored delegate request is missing the model-provided task_name")
        delegate_result = next(
            (message for message in stored if message.kind == "tool_result"),
            None,
        )
        if delegate_result is None:
            failures.append("stored major context is missing the subagent start result")
            delegate_output: dict[str, object] = {}
        else:
            delegate_payload = json.loads(delegate_result.content)
            raw_output = delegate_payload.get("output", {})
            delegate_output = raw_output if isinstance(raw_output, dict) else {}
        if delegate_output.get("task_name") != TASK_NAME:
            failures.append("main context is missing the delegated task name")
        if delegate_output.get("runtime_id") != subagent_runtime_id:
            failures.append("main context runtime_id does not match the nested agent id")
        completion_message = next(
            (message for message in stored if message.origin == "subagent"),
            None,
        )
        if completion_message is None or SUMMARY_MARKER not in completion_message.content:
            failures.append("stored major context is missing the subagent completion input")
            completion_payload: dict[str, object] = {}
        else:
            completion_payload = json.loads(completion_message.content.split("\n", 1)[1])
        subagent_runtime_id = delegate_output.get("runtime_id")
        if not isinstance(subagent_runtime_id, str):
            failures.append("delegate result is missing the one-shot subagent runtime id")
        else:
            runtime_record = app.storage.runtimes.load(subagent_runtime_id)
            if runtime_record is None:
                failures.append("one-shot subagent runtime record was not persisted")
            elif runtime_record.runtime_kind != "subagent":
                failures.append("delegated runtime has the wrong runtime kind")
            elif runtime_record.summary_status != "finished":
                failures.append(
                    "delegated runtime did not finish successfully: "
                    f"{runtime_record.summary_status}"
                )
            elif (
                runtime_record.parent_runtime_id
                != persisted_after_delegation.main_runtime_id
            ):
                failures.append("subagent runtime lost its parent runtime correlation")
            if app.runtime_registry.get(subagent_runtime_id) is not None:
                failures.append("terminal subagent runtime remained in the live registry")
        if "agent_feedback" in delegate_output:
            failures.append("main context still contains the removed agent_feedback wrapper")
        critical_steps = completion_payload.get("critical_steps")
        if (
            not isinstance(critical_steps, list)
            or not critical_steps
            or CRITICAL_STEP_MARKER not in str(critical_steps[0])
        ):
            failures.append("main context is missing the subagent's critical steps")
        task_result = completion_payload.get("content")
        if not isinstance(task_result, str) or SUMMARY_MARKER not in task_result:
            failures.append("main context is missing the subagent result")
        if [message.role for message in stored_subagent] != [
            "system",
            "user",
            "agent",
            "user",
            "agent",
            "user",
            "agent",
        ]:
            failures.append("stored subagent messages are missing shell tool turns")
        if sum(len(message.tool_calls) for message in stored_subagent) != 2:
            failures.append("stored subagent transcript does not identify both shell calls")
        if CHURN_MARKER not in stored_subagent_text:
            failures.append("stored subagent transcript is missing shell results")
        persisted_sessions = app.session_service.list_sessions()
        if len(persisted_sessions) != 1:
            failures.append("delegation created a standalone session")
        else:
            persisted_session = persisted_sessions[0]
            if set(persisted_session.agents) != {
                persisted_session.main_runtime_id,
                subagent_runtime_id,
            }:
                failures.append("shared session does not contain both agent records")
            nested_agent = persisted_session.agents.get(subagent_runtime_id)
            if nested_agent is None or nested_agent.parent_runtime_id != persisted_session.main_runtime_id:
                failures.append("nested agent is missing its parent_runtime_id")
            if nested_agent is None or nested_agent.task_name != TASK_NAME:
                failures.append("nested agent is missing its delegated task_name")
            if (
                isinstance(subagent_runtime_id, str)
                and subagent_runtime_id not in persisted_session.runtime_ids
            ):
                failures.append("session is missing its delegated runtime reference")
        if follow_up_major is None:
            failures.append("no later major-agent model call was recorded")
        else:
            follow_up_context = follow_up_major.context_text()
            if SUMMARY_MARKER not in follow_up_context:
                failures.append("later major context lost the persisted subagent result")
            if CRITICAL_STEP_MARKER not in follow_up_context:
                failures.append("later major context lost the persisted critical steps")
            if str(subagent_runtime_id) not in follow_up_context:
                failures.append("later major context lost the subagent runtime id")
            if CHURN_MARKER in follow_up_context:
                failures.append("later major context leaked persisted subagent shell churn")

        print("\n=== ISOLATION CHECKS ===")
        print(f"major model calls: {len(major_calls)}, subagent model calls: {len(subagent_calls)}")
        print(f"churn marker '{CHURN_MARKER}' in major context: {CHURN_MARKER in major_context}")
        print(f"churn marker '{CHURN_MARKER}' in subagent context: {CHURN_MARKER in subagent_context}")
        print(f"result marker '{SUMMARY_MARKER}' in major final context: "
              f"{SUMMARY_MARKER in final_major.context_text()}")
        print(
            f"result marker persisted into later major context: "
            f"{follow_up_major is not None and SUMMARY_MARKER in follow_up_major.context_text()}"
        )
        print(
            f"critical steps persisted into later major context: "
            f"{follow_up_major is not None and CRITICAL_STEP_MARKER in follow_up_major.context_text()}"
        )
        print(
            f"subagent runtime id persisted into later major context: "
            f"{follow_up_major is not None and str(subagent_runtime_id) in follow_up_major.context_text()}"
        )
        print(
            f"stored subagent shell calls: "
            f"{sum(len(message.tool_calls) for message in stored_subagent)}"
        )

        if failures:
            raise RuntimeError("Isolation checks failed:\n- " + "\n- ".join(failures))

        bus.close_input()
        loop.join(timeout=5.0)

    print("\nsubagent context test passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
