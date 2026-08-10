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
from dataclasses import dataclass, field
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from aiix.bootstrap import build_application  # noqa: E402
from aiix.domain.models import MessageRecord  # noqa: E402
from aiix.runtime.agent import NullRuntimeEventSink, SubagentEventInfo  # noqa: E402
from aiix.runtime.mock_gateway import MockModelGateway  # noqa: E402
from aiix.runtime.model_gateway import canonical_gateway_inputs  # noqa: E402

# The churn marker the subagent's shell scans emit, and a marker from the
# summary that is allowed to cross back into the major context.
CHURN_MARKER = "SUBAGENT_SCAN"
SUMMARY_MARKER = "ShellCommandPolicy"
CRITICAL_STEP_MARKER = "Hypothesis:"
TASK_NAME = "inspect shell command policy"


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
        if "call_subagent" in tool_names:
            role = "major"
        elif system_prompt and "coding engineer" in system_prompt.lower():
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
        messages, tools, system_prompt = canonical_gateway_inputs(context)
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


class ConsoleEventSink(NullRuntimeEventSink):
    """Print a concise trace of runtime activity, including subagent brackets.

    Subagent inner events are recognized by their agent id, which the start
    bracket announces. This mirrors how a UI groups nested activity in one session.
    """

    def __init__(self) -> None:
        self._subagent_agents: set[str] = set()

    @property
    def subagent_agent_ids(self) -> set[str]:
        """Return nested agent ids announced by subagent start events."""

        return set(self._subagent_agents)

    def _marker(self, agent_id: str) -> str:
        return "  sub|" if agent_id in self._subagent_agents else "major|"

    def on_tool_call_requested(self, request) -> None:
        print(f"{self._marker(request.agent_id)} tool requested: "
              f"{request.tool_name} {request.arguments}")

    def on_tool_completed(self, request, result) -> None:
        print(f"{self._marker(request.agent_id)} tool completed: "
              f"{request.tool_name} (rc={result.return_code})")

    def on_subagent_started(self, info: SubagentEventInfo) -> None:
        self._subagent_agents.add(info.subagent_agent_id)
        print(f"major| >>> subagent started: {info.subagent_type} ({info.subagent_agent_id})")

    def on_subagent_completed(self, info: SubagentEventInfo) -> None:
        print(
            f"major| <<< subagent completed: {info.subagent_type} "
            f"(tool_calls={info.tool_calls}, refs={info.reference_count}, "
            f"confidence={info.confidence})"
        )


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
            "role": "assistant",
            "content": "Legacy final answer.",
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
        app = build_application(data_root=Path(temp_dir), model_gateway=recorder)

        session = app.session_service.create_session(title="subagent context test")
        print(f"session: {session.session_id}")
        main_agent = session.agents[session.main_agent_id]
        print(f"major instruction chain: {main_agent.config['instruction_names']}\n")

        event_sink = ConsoleEventSink()
        result = app.runtime.run_message(
            session_id=session.session_id,
            user_message="run subagent demo",
            event_sink=event_sink,
        )
        print(f"\nfinal assistant reply:\n  {result.response_text}")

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

        if len(event_sink.subagent_agent_ids) != 1:
            raise RuntimeError(
                "Expected exactly one nested subagent, found "
                f"{sorted(event_sink.subagent_agent_ids)}."
            )
        subagent_agent_id = next(iter(event_sink.subagent_agent_ids))
        expected_delegation_record = (
            f"delegate the {TASK_NAME} to the subagent "
            f"(agent_id: {subagent_agent_id})"
        )
        stored_subagent = app.session_service.list_messages(
            session.session_id,
            subagent_agent_id,
        )

        # Drive a later turn through the normal storage-backed context builder.
        # Its first model call must still contain the prior compact delegate
        # result, proving the summary crossed the persistence boundary.
        prior_call_count = len(recorder.calls)
        app.runtime.run_message(
            session_id=session.session_id,
            user_message="follow-up after delegation",
            event_sink=NullRuntimeEventSink(),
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
        if any(
            set(call.tool_names) != {"call_subagent", "shell_command"}
            for call in major_calls
        ):
            failures.append("major agent received the wrong tool surface")
        if any(
            set(call.tool_names) != {"apply_patch", "shell_command"}
            for call in subagent_calls
        ):
            failures.append("coding subagent did not receive shell + apply_patch only")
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
            "assistant",
            "tool",
            "assistant",
        ]:
            failures.append("stored major messages are missing the delegate tool turn")
        delegate_request = next(
            (message for message in stored if message.tool_calls),
            None,
        )
        if (
            delegate_request is None
            or len(delegate_request.tool_calls) != 1
            or delegate_request.tool_calls[0].get("name") != "call_subagent"
        ):
            failures.append("stored major assistant message is missing the delegate request")
        elif (
            delegate_request.tool_calls[0].get("arguments", {}).get("task_name")
            != TASK_NAME
        ):
            failures.append("stored delegate request is missing the model-provided task_name")
        delegate_result = next(
            (message for message in stored if message.role == "tool"),
            None,
        )
        if delegate_result is None or SUMMARY_MARKER not in delegate_result.content:
            failures.append("stored major tool result is missing the subagent result")
            delegate_output: dict[str, object] = {}
        else:
            delegate_payload = json.loads(delegate_result.content)
            raw_output = delegate_payload.get("output", {})
            delegate_output = raw_output if isinstance(raw_output, dict) else {}
        if delegate_output.get("task_name") != TASK_NAME:
            failures.append("main context is missing the delegated task name")
        if delegate_output.get("agent_id") != subagent_agent_id:
            failures.append("main context agent_id does not match the nested agent id")
        if delegate_output.get("delegation_record") != expected_delegation_record:
            failures.append("main context is missing the explicit delegation record")
        if "agent_feedback" in delegate_output:
            failures.append("main context still contains the removed agent_feedback wrapper")
        critical_steps = delegate_output.get("critical_steps")
        if (
            not isinstance(critical_steps, list)
            or not critical_steps
            or CRITICAL_STEP_MARKER not in str(critical_steps[0])
        ):
            failures.append("main context is missing the subagent's critical steps")
        task_result = delegate_output.get("result")
        if not isinstance(task_result, str) or SUMMARY_MARKER not in task_result:
            failures.append("main context is missing the subagent result")
        if [message.role for message in stored_subagent] != [
            "system",
            "user",
            "assistant",
            "tool",
            "assistant",
            "tool",
            "assistant",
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
                persisted_session.main_agent_id,
                subagent_agent_id,
            }:
                failures.append("shared session does not contain both agent records")
            nested_agent = persisted_session.agents.get(subagent_agent_id)
            if nested_agent is None or nested_agent.parent_agent_id != persisted_session.main_agent_id:
                failures.append("nested agent is missing its parent_agent_id")
            if nested_agent is None or nested_agent.task_name != TASK_NAME:
                failures.append("nested agent is missing its delegated task_name")
        if follow_up_major is None:
            failures.append("no later major-agent model call was recorded")
        else:
            follow_up_context = follow_up_major.context_text()
            if SUMMARY_MARKER not in follow_up_context:
                failures.append("later major context lost the persisted subagent result")
            if CRITICAL_STEP_MARKER not in follow_up_context:
                failures.append("later major context lost the persisted critical steps")
            if expected_delegation_record not in follow_up_context:
                failures.append("later major context lost the persisted delegation record")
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
            f"delegation record persisted into later major context: "
            f"{follow_up_major is not None and expected_delegation_record in follow_up_major.context_text()}"
        )
        print(
            f"stored subagent shell calls: "
            f"{sum(len(message.tool_calls) for message in stored_subagent)}"
        )

        if failures:
            raise RuntimeError("Isolation checks failed:\n- " + "\n- ".join(failures))

    print("\nsubagent context test passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
