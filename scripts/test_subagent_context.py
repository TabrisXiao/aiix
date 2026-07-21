"""Inspect and verify subagent context isolation against the mock backend.

This test drives the runtime in-process with a recording model gateway so it can
show exactly what the major agent's model sees versus what the subagent's model
sees. It then asserts the core isolation guarantee: the subagent's search/read
"churn" stays in the subagent context and never reaches the major conversation.

Run it with:

    python scripts/test_subagent_context.py
"""

from __future__ import annotations

import os
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from aiix.bootstrap import build_application  # noqa: E402
from aiix.runtime.agent import NullRuntimeEventSink, SubagentEventInfo  # noqa: E402
from aiix.runtime.mock_gateway import MockModelGateway  # noqa: E402

# The churn marker the subagent's shell scans emit, and a marker from the
# summary that is allowed to cross back into the major context.
CHURN_MARKER = "SUBAGENT_SCAN"
SUMMARY_MARKER = "ShellCommandPolicy"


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
        if "delegate_to_subagent" in tool_names:
            role = "major"
        elif system_prompt and "codebase explorer" in system_prompt.lower():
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

    Subagent inner events are recognized by their session id, which the start
    bracket announces. This mirrors how a UI would group nested activity.
    """

    def __init__(self) -> None:
        self._subagent_sessions: set[str] = set()

    def _marker(self, session_id: str) -> str:
        return "  sub|" if session_id in self._subagent_sessions else "major|"

    def on_tool_call_requested(self, request) -> None:
        print(f"{self._marker(request.session_id)} tool requested: "
              f"{request.tool_name} {request.arguments}")

    def on_tool_completed(self, request, result) -> None:
        print(f"{self._marker(request.session_id)} tool completed: "
              f"{request.tool_name} (rc={result.return_code})")

    def on_subagent_started(self, info: SubagentEventInfo) -> None:
        self._subagent_sessions.add(info.subagent_session_id)
        print(f"major| >>> subagent started: {info.subagent_type} ({info.subagent_session_id})")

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

    with tempfile.TemporaryDirectory() as temp_dir:
        os.environ["AIIX_MODEL_BACKEND"] = "mock"
        recorder = RecordingModelGateway(inner=MockModelGateway())
        app = build_application(data_root=Path(temp_dir), model_gateway=recorder)

        session = app.session_service.create_session(title="subagent context test")
        print(f"session: {session.session_id}")
        print(f"major instruction chain: {session.session_config['instruction_names']}\n")

        result = app.runtime.run_message(
            session_id=session.session_id,
            user_message="run subagent demo",
            event_sink=ConsoleEventSink(),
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

        # --- Assertions: the isolation guarantee ---
        major_context = "\n".join(call.context_text() for call in major_calls)
        subagent_context = "\n".join(call.context_text() for call in subagent_calls)
        stored_text = "\n".join(message.content for message in stored)

        failures: list[str] = []
        if CHURN_MARKER in major_context:
            failures.append("major context leaked subagent search churn (CHURN_MARKER present)")
        if CHURN_MARKER not in subagent_context:
            failures.append("subagent context did not contain the search churn it produced")
        if SUMMARY_MARKER not in final_major.context_text():
            failures.append("major final context is missing the subagent summary")
        if CHURN_MARKER in stored_text:
            failures.append("stored major messages leaked subagent search churn")

        print("\n=== ISOLATION CHECKS ===")
        print(f"major model calls: {len(major_calls)}, subagent model calls: {len(subagent_calls)}")
        print(f"churn marker '{CHURN_MARKER}' in major context: {CHURN_MARKER in major_context}")
        print(f"churn marker '{CHURN_MARKER}' in subagent context: {CHURN_MARKER in subagent_context}")
        print(f"summary marker '{SUMMARY_MARKER}' in major final context: "
              f"{SUMMARY_MARKER in final_major.context_text()}")

        if failures:
            raise RuntimeError("Isolation checks failed:\n- " + "\n- ".join(failures))

    print("\nsubagent context test passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
