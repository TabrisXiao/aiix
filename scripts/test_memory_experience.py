"""Verify the turn-end failure sweep that records diagnosed failures as experience."""

from __future__ import annotations

import json
import sys
import tempfile
from io import StringIO
from pathlib import Path
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parent))

from aiix.bootstrap import build_application  # noqa: E402
from aiix.domain.memory import ExperienceMemory  # noqa: E402
from aiix.domain.models import InformationMetadata, MessageRecord  # noqa: E402
from aiix.orchestration.ports import InterfaceEndpoint  # noqa: E402
from aiix.runtime.memory_experience import (  # noqa: E402
    PENDING_LESSONS_KEY,
    ExperienceSweeper,
    is_failed_result,
    registered_experience,
    render_trace,
)
from aiix.runtime.memory_tools import MemoryWorker  # noqa: E402
from aiix.runtime.mock_gateway import MockModelGateway  # noqa: E402
from aiix.runtime.model_gateway import ModelResponse, RequestedToolCall  # noqa: E402
from aiix.runtime.tool_gateway import DisabledToolGateway  # noqa: E402
from aiix.orchestration.event_contract import Source, build_workflow_package  # noqa: E402
from aiix_cli.renderer import GLOW, GREEN, CliRenderer  # noqa: E402
from aiix_interface import InterfaceConfig  # noqa: E402
from inproc_harness import InProcApp  # noqa: E402

_SWEEP_MARKER = "Review one finished agent turn in which some tool calls failed"
_FILE_MARKER = "File lessons that subagents learned into the agent's experience memory"
_LESSON = {
    "situation": "Running grep in PowerShell",
    "lesson": "grep is not installed; use Select-String or rg instead.",
}


class _SweepGateway(MockModelGateway):
    """Answer sweep calls from a script and record their prompts."""

    def __init__(self) -> None:
        super().__init__()
        self.sweeps: list[object] = []
        self.prompts: list[str] = []
        self.filings: list[object] = []
        self.filing_prompts: list[str] = []

    def complete_for_session(self, session_config, messages, tools, system_prompt=None):
        if system_prompt and _SWEEP_MARKER in system_prompt:
            self.prompts.append(messages[0].content)
            reply = self.sweeps.pop(0) if self.sweeps else "not json"
            return ModelResponse(content=reply if isinstance(reply, str) else json.dumps(reply))
        if system_prompt and _FILE_MARKER in system_prompt:
            self.filing_prompts.append(messages[0].content)
            reply = self.filings.pop(0) if self.filings else {"experiences": []}
            return ModelResponse(content=json.dumps(reply))
        return super().complete_for_session(session_config, messages, tools, system_prompt)


def _record(role: str, content: str, *, kind: str = "message", name=None, calls=None, origin=None):
    return MessageRecord(
        sys=InformationMetadata(info_id=f"info_{abs(hash((role, content))) % 10**8}"),
        role=role,
        content=content,
        created_at="2026-10-26T00:00:00Z",
        origin=origin or ("tool" if kind == "tool_result" else "user" if role == "user" else "agent"),
        kind=kind,
        name=name,
        tool_calls=calls or [],
    )


def _result(name: str, **payload) -> MessageRecord:
    return _record("user", json.dumps({"tool_name": name, **payload}), kind="tool_result", name=name)


def _test_failure_detection() -> None:
    assert is_failed_result(_result("shell_command", success=False, error="not recognized"))
    assert is_failed_result(_result("shell_command", success=True, return_code=1))
    assert not is_failed_result(_result("shell_command", success=True, return_code=0))
    assert not is_failed_result(
        _result("shell_command", success=False, error="User rejected the tool call request.")
    )
    assert not is_failed_result(_result("memory_search", success=False, error="x"))
    assert not is_failed_result(_record("user", "plain message"))

    calls = [{"name": "memory_register", "arguments": {"memory_class": "experience", "note": "n"}}]
    assert registered_experience([_record("agent", "noted", calls=calls)])
    other = [{"name": "memory_register", "arguments": {"memory_class": "terms", "note": "n"}}]
    assert not registered_experience([_record("agent", "noted", calls=other)])

    trace = render_trace(
        [
            _record("system", "runtime environment"),
            _record("user", "find TODOs"),
            _record("agent", "Searching.", calls=[{"name": "shell_command", "arguments": {"command": "grep TODO"}}]),
            _result("shell_command", success=False, error="grep is not recognized"),
            _record("agent", "grep is missing on this machine; used rg instead."),
        ]
    )
    lines = trace.splitlines()
    assert lines[0] == "[user] find TODOs"
    assert lines[1].startswith("[agent] Searching. [calls: shell_command(")
    assert lines[2].startswith("[FAILED result shell_command]")
    assert "runtime environment" not in trace

    long_trace = render_trace(
        [_record("user", "start")]
        + [_result("shell_command", success=True, output="x" * 700, n=index) for index in range(40)]
    )
    assert "steps omitted" in long_trace and long_trace.splitlines()[0] == "[user] start"
    print("failure detection, registered check, trace rendering: ok")


def _turn(app, session, *, failed: bool, register: bool = False, runtime_id=None) -> int:
    runtime_id = runtime_id or session.main_runtime_id
    start = len(app.session_service.get_agent(session.session_id, runtime_id).messages)

    def say(role, content, **extra):
        app.session_service.save_message(
            session_id=session.session_id,
            runtime_id=runtime_id,
            role=role,
            content=content,
            origin=extra.pop("origin", "user" if role == "user" else "agent"),
            **extra,
        )

    say("user", "Find the TODO comments.")
    call_id = f"call_{uuid4().hex[:8]}"
    calls = [{"sys": {"info_id": call_id, "parent_id": None}, "name": "shell_command", "arguments": {"command": "grep -r TODO ."}}]
    if register:
        calls.append(
            {
                "sys": {"info_id": f"call_{uuid4().hex[:8]}", "parent_id": None},
                "name": "memory_register",
                "arguments": {"memory_class": "experience", "note": "grep missing"},
            }
        )
    say("agent", "Searching.", tool_calls=calls)
    payload = (
        {"tool_name": "shell_command", "success": False, "error": "'grep' is not recognized"}
        if failed
        else {"tool_name": "shell_command", "success": True, "return_code": 0}
    )
    say("user", json.dumps(payload), origin="tool", kind="tool_result", name="shell_command", parent_id=call_id)
    say("agent", "grep is not installed here, so I used rg instead.")
    return start


def _test_sweep_rules(root: Path) -> None:
    gateway = _SweepGateway()
    app = build_application(data_root=root, model_gateway=gateway, tool_gateway=DisabledToolGateway())
    try:
        sweeper = app.experience_sweeper
        session = app.session_service.create_session(title="Sweep")
        sid, rid = session.session_id, session.main_runtime_id

        # Without the write lease nothing is swept.
        start = _turn(app, session, failed=True)
        assert sweeper.sweep(sid, rid, start) == 0 and gateway.prompts == []

        assert app.memory_service.claim(sid)
        gateway.sweeps.append({"experiences": [{"action": "add", "item": _LESSON, "replaces": None}]})
        assert sweeper.sweep(sid, rid, start) == 1
        assert app.memory_service.list_items("experience") == [ExperienceMemory(**_LESSON)]
        assert "[FAILED result shell_command]" in gateway.prompts[0]
        assert "Existing experience items:\n(none)" in gateway.prompts[0]

        # No failure, or experience the agent registered itself: no model call.
        calls = len(gateway.prompts)
        assert sweeper.sweep(sid, rid, _turn(app, session, failed=False)) == 0
        assert sweeper.sweep(sid, rid, _turn(app, session, failed=True, register=True)) == 0
        assert len(gateway.prompts) == calls

        # An undiagnosed failure (empty list) or a garbled reply stores nothing.
        gateway.sweeps.extend([{"experiences": []}, "garbled"])
        assert sweeper.sweep(sid, rid, _turn(app, session, failed=True)) == 0
        assert sweeper.sweep(sid, rid, _turn(app, session, failed=True)) == 0

        # An update replaces the lesson it revises; a secret is never stored.
        revised = {"situation": "Searching files on Windows", "lesson": "Use rg; grep and findstr differ."}
        gateway.sweeps.append(
            {
                "experiences": [
                    {"action": "update", "item": revised, "replaces": 1},
                    {"action": "add", "item": {"situation": "Login", "lesson": "password: hunter2-secret"}},
                ]
            }
        )
        assert sweeper.sweep(sid, rid, _turn(app, session, failed=True)) == 1
        assert app.memory_service.list_items("experience") == [ExperienceMemory(**revised)]
    finally:
        app.stop()

    off = build_application(
        data_root=root / "off",
        model_gateway=gateway,
        tool_gateway=DisabledToolGateway(),
        memory_defaults={"experience": {"enabled": False}},
    )
    try:
        session = off.session_service.create_session(title="Off")
        assert off.memory_service.claim(session.session_id)
        calls = len(gateway.prompts)
        start = _turn(off, session, failed=True)
        assert off.experience_sweeper.sweep(session.session_id, session.main_runtime_id, start) == 0
        assert len(gateway.prompts) == calls
    finally:
        off.stop()
    print("sweep: lease, no-failure, self-registered, undiagnosed, update, secret, switch: ok")


class _FailingTurnGateway(_SweepGateway):
    """Main agent calls a tool that fails, then explains why and answers."""

    def complete_context(self, context) -> ModelResponse:  # noqa: ANN001
        results = [m for m in context.messages if m.kind == "tool_result"]
        if not results:
            return ModelResponse(
                content="Delegating.",
                tool_calls=[
                    RequestedToolCall(
                        id="sig_bad_delegate",
                        name="start_subagent",
                        arguments={"area": "no_such_area", "task_name": "x", "task": "y"},
                    )
                ],
            )
        return ModelResponse(content="That area does not exist; general handles it instead.")


def _test_sweep_after_real_turn(root: Path) -> None:
    gateway = _FailingTurnGateway()
    lesson = {"situation": "Delegating to a subagent", "lesson": "Only listed working areas exist."}
    gateway.sweeps.append({"experiences": [{"action": "add", "item": lesson, "replaces": None}]})
    app = InProcApp(InterfaceConfig.default(workspace=root / "orchestrated"), model_gateway=gateway)
    app.start()
    try:
        app.protocol.handle_input("Delegate this please.")
        assert app.wait_for(
            lambda event: event.data_type is InterfaceEndpoint.PortDataType.RUN_RESPONSE,
            timeout=10,
        )
        assert app.context.memory_tools.wait_idle()
        assert gateway.prompts and "[FAILED result start_subagent]" in gateway.prompts[0]
        assert app.context.memory_service.list_items("experience") == [ExperienceMemory(**lesson)]
    finally:
        app.stop()
    print("sweep runs after a completed main-agent turn: ok")


def _test_subagent_lessons_wait_for_main(root: Path) -> None:
    gateway = _SweepGateway()
    app = build_application(data_root=root, model_gateway=gateway, tool_gateway=DisabledToolGateway())
    try:
        session = app.session_service.create_session(title="Delegation")
        sid = session.session_id

        def child(name: str):
            return app.session_service.create_agent(
                sid,
                agent_area="software_engineering",
                parent_runtime_id=session.main_runtime_id,
                task_name=name,
                agent_config={"agent_area": "software_engineering", "enable_memory": False},
            )

        first, second = child("search"), child("build")
        assert app.memory_service.claim(sid)
        live: set[str] = {first.runtime_id, second.runtime_id}
        sweeper = ExperienceSweeper(
            app.memory_service,
            MemoryWorker(gateway),
            app.session_service,
            app.memory_tools.submit,
            runtime_live=lambda runtime_id: runtime_id in live,
        )

        # Each subagent turn is extracted against nothing, into its own record.
        gateway.sweeps.append({"experiences": [{"action": "add", "item": _LESSON}]})
        sweeper.on_subagent_turn_finished(
            sid, first.runtime_id, _turn(app, session, failed=True, runtime_id=first.runtime_id)
        )
        assert "Existing experience items:\n(none)" in gateway.prompts[-1]
        assert app.memory_service.list_items("experience") == []
        stored = app.session_service.get_agent(sid, first.runtime_id).metadata
        assert stored[PENDING_LESSONS_KEY] == [_LESSON]

        build_lesson = {"situation": "Building on Windows", "lesson": "make is absent; use the build script."}
        gateway.sweeps.append({"experiences": [{"action": "add", "item": build_lesson}]})
        sweeper.on_subagent_turn_finished(
            sid, second.runtime_id, _turn(app, session, failed=True, runtime_id=second.runtime_id)
        )

        # While a subagent may still produce lessons, nothing is filed.
        assert sweeper.subagents_running(sid) and not sweeper.ready_to_file(sid)
        # Finished subagents report a final status, or are no longer live.
        app.session_service.update_agent_metadata(
            sid, first.runtime_id, {"conversation_status": {"last_turn_status": "completed"}}
        )
        assert sweeper.subagents_running(sid)
        live.discard(second.runtime_id)
        assert not sweeper.subagents_running(sid) and sweeper.ready_to_file(sid)

        # One worker call files every pending lesson against the current queue.
        app.memory_service.register(
            sid, ExperienceMemory(situation="Searching files", lesson="Prefer rg.")
        )
        gateway.filings.append(
            {
                "experiences": [
                    {"action": "update", "item": _LESSON, "replaces": 1},
                    {"action": "add", "item": build_lesson, "replaces": None},
                ]
            }
        )
        assert sweeper.file_pending(sid) == 2
        assert len(gateway.filing_prompts) == 1
        prompt = gateway.filing_prompts[0]
        assert "Searching files" in prompt and "grep is not installed" in prompt
        assert "make is absent" in prompt
        assert app.memory_service.list_items("experience") == [
            ExperienceMemory(**build_lesson),
            ExperienceMemory(**_LESSON),
        ]
        assert sweeper.pending_lessons(sid) == {}
        assert sweeper.file_pending(sid) == 0 and len(gateway.filing_prompts) == 1

        # A subagent turn without a failure extracts nothing and costs no call.
        calls = len(gateway.prompts)
        sweeper.on_subagent_turn_finished(
            sid, first.runtime_id, _turn(app, session, failed=False, runtime_id=first.runtime_id)
        )
        assert len(gateway.prompts) == calls and sweeper.pending_lessons(sid) == {}

        # Memory turned off on the main agent covers its subagents too.
        app.session_service.update_agent_config(sid, session.main_runtime_id, {"enable_memory": False})
        sweeper.on_subagent_turn_finished(
            sid, first.runtime_id, _turn(app, session, failed=True, runtime_id=first.runtime_id)
        )
        assert len(gateway.prompts) == calls and sweeper.pending_lessons(sid) == {}
    finally:
        app.stop()
    print("subagent lessons: saved in their record, filed once in one call: ok")


class _DelegatingGateway(_SweepGateway):
    """Main delegates; the subagent fails a command, learns why, and reports back."""

    def __init__(self) -> None:
        super().__init__()
        self.app = None
        self.memory_at_response: list[object] | None = None

    def complete_context(self, context) -> ModelResponse:  # noqa: ANN001
        results = [m for m in context.messages if m.kind == "tool_result"]
        if context.origin.parent_runtime_id is not None:
            if not results:
                return ModelResponse(
                    content="Searching with grep.",
                    tool_calls=[
                        RequestedToolCall(
                            id="sig_sub_grep",
                            name="shell_command",
                            arguments={"command": "aiix_no_such_command_for_tests"},
                        )
                    ],
                )
            return ModelResponse(
                content=(
                    "CRITICAL STEPS:\n- The command is not installed here.\n"
                    "RESULT:\nUsed another approach.\nREFERENCES:\n- none\n"
                    "CONFIDENCE:\n0.8"
                )
            )
        if any(message.origin == "subagent" for message in context.messages):
            # The main agent is about to respond: the lesson must already be filed.
            self.memory_at_response = list(
                self.app.context.memory_service.list_items("experience")
            )
            return ModelResponse(content="The subagent finished.")
        return ModelResponse(
            content="Delegating.",
            tool_calls=[
                RequestedToolCall(
                    id="sig_delegate_search",
                    name="start_subagent",
                    arguments={
                        "area": "software_engineering",
                        "task_name": "search",
                        "task": "Find the TODO comments.",
                    },
                )
            ],
        )


def _test_subagent_lessons_end_to_end(root: Path) -> None:
    gateway = _DelegatingGateway()
    gateway.sweeps.append({"experiences": [{"action": "add", "item": _LESSON}]})
    gateway.filings.append({"experiences": [{"action": "add", "item": _LESSON}]})
    app = InProcApp(InterfaceConfig.default(workspace=root / "delegated"), model_gateway=gateway)
    gateway.app = app
    app.start()
    try:
        app.protocol.handle_input("Find the TODO comments.")
        assert app.wait_for(
            lambda event: event.data_type is InterfaceEndpoint.PortDataType.RUN_RESPONSE
            and getattr(event.payload, "content", "") == "The subagent finished.",
            timeout=30,
        ), "delegated run did not finish"
        assert gateway.prompts, "the subagent turn was not extracted"
        assert "[FAILED result shell_command]" in gateway.prompts[0]
        assert gateway.memory_at_response == [ExperienceMemory(**_LESSON)]

        # The frontend is told when filing starts and when it is done, before the
        # main agent's response.
        with app._lock:  # noqa: SLF001
            events = list(app.events)
        marks = [
            (index, event.payload)
            for index, event in enumerate(events)
            if event.data_type is InterfaceEndpoint.PortDataType.MEMORY_INTEGRATION
        ]
        assert [payload.status for _, payload in marks] == ["started", "completed"]
        assert marks[0][1].lessons == 1 and marks[1][1].stored == 1
        response_index = next(
            index
            for index, event in enumerate(events)
            if event.data_type is InterfaceEndpoint.PortDataType.RUN_RESPONSE
            and getattr(event.payload, "content", "") == "The subagent finished."
        )
        assert marks[1][0] < response_index

        # The CLI shows both lines, glowing then green where colors are on.
        plain = StringIO()
        renderer = CliRenderer(output_stream=plain, simple=True)
        renderer.set_interactive(True)
        for _, payload in marks:
            renderer.render_item(
                build_workflow_package(
                    InterfaceEndpoint.PortDataType.MEMORY_INTEGRATION,
                    payload,
                    source=Source.ORCHESTRATOR,
                    final=False,
                )
            )
        assert plain.getvalue().splitlines() == [
            "memory> learnt some lessons and integrating them into memory...",
            "memory> Memory integration done.",
        ]
        colored = StringIO()
        renderer = CliRenderer(output_stream=colored, simple=True)
        renderer._color_mode = "ansi"  # noqa: SLF001
        for _, payload in marks:
            renderer.render_item(
                build_workflow_package(
                    InterfaceEndpoint.PortDataType.MEMORY_INTEGRATION,
                    payload,
                    source=Source.ORCHESTRATOR,
                    final=False,
                )
            )
        assert colored.getvalue().startswith(GLOW) and f"{GREEN}memory> Memory integration done." in colored.getvalue()
    finally:
        app.stop()
    print("subagent lesson filed before the main agent responds: ok")


def main() -> int:
    _test_failure_detection()
    with tempfile.TemporaryDirectory(prefix="aiix-memory-experience-") as raw_root:
        root = Path(raw_root)
        _test_sweep_rules(root / "rules")
        _test_sweep_after_real_turn(root)
        _test_subagent_lessons_wait_for_main(root / "subagent")
        _test_subagent_lessons_end_to_end(root)
    print("memory experience test passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
