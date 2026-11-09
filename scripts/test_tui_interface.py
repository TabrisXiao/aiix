"""Headless smoke test for the TUI's shared InterfaceProtocol integration."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

from rich.text import Text
from textual import events
from textual.css.query import NoMatches
from textual.geometry import Offset
from textual.selection import Selection
from textual.widgets import RichLog, Static

from aiix.orchestration.event_contract import (
    AgentMessage,
    MemoryIntegration,
    Source,
    TaskFlowNode,
    TaskFlowUpdated,
    build_workflow_package,
)
from aiix.orchestration.ports import InterfaceEndpoint
from aiix_tui import __version__
from aiix_tui.app import (
    AIIX_THEME,
    HIDE_TERMINAL_CURSOR,
    AiixApp,
    InteractionOptionList,
    SessionOptionList,
    SessionPickerScreen,
)
from aiix_tui.views import ENGINE_VIEWS, BaseView, view_class_for_engine
from aiix_tui.views.base import (
    MEMORY_DONE_STYLE,
    MEMORY_DONE_TEXT,
    MEMORY_INTEGRATING_TEXT,
    TASK_FLOW_DONE_STYLE,
    TASK_FLOW_PENDING_STYLE,
    TASK_FLOW_RUNNING_STYLE,
    THINKING_STYLE,
    THINKING_TEXT,
)
from aiix_interface import confirmation_interaction


def _transcript(app: AiixApp) -> str:
    """Return the current RichLog contents as plain text."""

    return "\n".join(line.text for line in app.query_one("#transcript", RichLog).lines)


async def _wait_for(app: AiixApp, pilot, text: str, timeout: float = 5.0) -> None:
    """Wait until transcript text appears or fail with the visible transcript."""

    iterations = max(1, int(timeout / 0.05))
    for _ in range(iterations):
        if text in _transcript(app):
            return
        await pilot.pause(0.05)
    raise AssertionError(f"Did not render {text!r}. Transcript:\n{_transcript(app)}")


async def _picker_options(app: AiixApp, pilot) -> SessionOptionList:
    """Wait until the picker's option list is mounted, focused, and highlighted."""

    for _ in range(100):
        screen = app.screen
        if isinstance(screen, SessionPickerScreen):
            try:
                options = screen.query_one("#session-options", SessionOptionList)
            except NoMatches:
                options = None
            if options is not None and options.highlighted == 0 and options.has_focus:
                return options
        await pilot.pause(0.05)
    raise AssertionError(f"Session picker did not become ready: {app.screen!r}")


async def _submit(app: AiixApp, pilot, text: str) -> None:
    """Submit one line through the real Composer widget."""

    composer = app.query_one("#composer")
    composer.replace_text(text)
    composer.focus()
    await pilot.press("enter")


def _seed_session(
    workspace: Path,
    *,
    session_id: str,
    title: str,
    updated_at: str,
    user_message: str | None,
    assistant_message: str | None,
    run_status: str | None = None,
    command_tool_calls: list[dict[str, object]] | None = None,
    extra_agents: dict[str, dict[str, object]] | None = None,
    engine: str | None = None,
) -> None:
    """Write one complete resumable session fixture."""

    sessions_dir = workspace / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)
    session_config = {
        "agent_area": "general",
        "instruction_prompt": "",
        "enable_memory": True,
        "max_iterations": 8,
    }
    if engine is not None:
        session_config["engine"] = engine
    messages = []
    if user_message is not None:
        messages.append(
            {
                "sys": {
                    "info_id": f"info_{session_id}_user",
                    "parent_id": None,
                },
                "role": "user",
                "origin": "user",
                "kind": "message",
                "content": user_message,
                "created_at": updated_at,
            }
        )
    if assistant_message is not None:
        messages.append(
            {
                "sys": {
                    "info_id": f"info_{session_id}_assistant",
                    "parent_id": f"info_{session_id}_user",
                },
                "role": "agent",
                "origin": "agent",
                "kind": "message",
                "content": assistant_message,
                "created_at": updated_at,
            }
        )
    payload = {
        "schema_version": 11,
        "session_id": session_id,
        "title": title,
        "status": "idle",
        "workspace": str(workspace),
        "updated_at": updated_at,
        "main_runtime_id": "runtime_agent_main",
        "runtime_ids": [
            "runtime_agent_main",
            *(extra_agents or {}).keys(),
        ],
        "agents": {
            "runtime_agent_main": {
                "model": "gpt-4.1-mini",
                "config": session_config,
                "metadata": (
                    {"conversation_status": {"last_turn_status": run_status}}
                    if run_status is not None
                    else {}
                ),
                "messages": messages,
                "created_at": updated_at,
                "updated_at": updated_at,
            }
        },
        "session_metadata": {},
        "command_tool_calls": command_tool_calls or [],
        "recovery_payload": {},
    }
    payload["agents"].update(extra_agents or {})
    session_dir = sessions_dir / session_id
    session_dir.mkdir(parents=False, exist_ok=True)
    (session_dir / "session.json").write_text(
        json.dumps(payload, indent=2),
        encoding="utf-8",
    )


async def _run() -> None:
    old_home = os.environ.get("AIIX_HOME")
    old_backend = os.environ.get("AIIX_MODEL_BACKEND")
    old_stream_command = os.environ.get("AIIX_MOCK_STREAM_COMMAND")
    try:
        with tempfile.TemporaryDirectory() as workspace:
            os.environ["AIIX_HOME"] = workspace
            os.environ["AIIX_MODEL_BACKEND"] = "mock"
            app = AiixApp()
            runtime_registry = None
            async with app.run_test() as pilot:
                assert app.theme == "aiix"
                assert app.get_css_variables()["panel"] == AIIX_THEME.panel
                header = app.query_one("#app-header")
                transcript = app.query_one("#transcript", RichLog)
                composer_row = app.query_one("#composer-row")
                assistant_bar = app.query_one("#assistant-bar")
                assert not app.query("#activity")
                assert header.region.y < transcript.region.y
                assert transcript.region.y < composer_row.region.y
                assert composer_row.region.y < assistant_bar.region.y
                assert str(app.query_one("#app-brand", Static).render()) == "aiix"
                assert str(app.query_one("#app-version", Static).render()) == f"v{__version__}"
                assert any(binding.action == "copy" for binding in app.BINDINGS)

                for _ in range(100):
                    if app._connected:
                        break
                    await pilot.pause(0.05)
                assert app._connected, _transcript(app)
                # A default session reports its engine and keeps the base view.
                assert app.client.session_engine == "normal_engine"
                assert type(app._view) is BaseView  # noqa: SLF001
                assert app.query_one("#output") is app._view  # noqa: SLF001
                assert app._orchestrator.context is not None  # noqa: SLF001
                runtime_registry = app._orchestrator.context.runtime_registry  # noqa: SLF001
                assert _transcript(app) == ""
                status_widget = app.query_one("#status", Static)
                assert "ready" not in str(status_widget.render()).lower()

                # A main-agent call's provider-reported prompt size updates the
                # context figure live; a subagent's never replaces it.
                def _inference_done(runtime_id: str, tokens: int, window: int) -> None:
                    app._view._on_control_event(  # noqa: SLF001
                        {
                            "type": "signal.agent.inference",
                            "data": {
                                "phase": "done",
                                "runtime_id": runtime_id,
                                "context_tokens": tokens,
                                "context_window": window,
                            },
                        }
                    )

                _inference_done("runtime_agent_1", 450_000, 1_000_000)
                assert "ctx 45% (450k used, 550k left)" in str(status_widget.render())
                app._view._subagent_runtime_ids.add("runtime_child")  # noqa: SLF001
                _inference_done("runtime_child", 900_000, 1_000_000)
                assert "ctx 45% (450k used, 550k left)" in str(status_widget.render())
                app._view._subagent_runtime_ids.clear()  # noqa: SLF001
                app._live_context = None  # noqa: SLF001
                app.refresh_status()

                # The indicator lives under the transcript, not inside it, so
                # it stays on the last line as output keeps arriving.
                indicator = app.query_one("#thinking", Static)
                app._begin_run()  # noqa: SLF001
                assert app._conversation_history() == ""  # noqa: SLF001
                assert indicator.display is False

                def _inference(runtime_id: str, phase: str) -> None:
                    app._view._on_control_event(  # noqa: SLF001
                        {
                            "type": "signal.agent.inference",
                            "data": {"phase": phase, "runtime_id": runtime_id},
                        }
                    )

                _inference("runtime_agent_1", "start")
                assert indicator.display is True
                content = indicator.render()
                assert content.plain == THINKING_TEXT
                assert any(
                    THINKING_STYLE.lower() in str(span.style).lower()
                    for span in content.spans
                )
                assert app._view._thinking_pulse is not None  # noqa: SLF001

                # Transcript output does not displace it, and it is not part of
                # the conversation history the user can copy.
                app._view._assistant("The actual response.")  # noqa: SLF001
                assert app._conversation_history() == "aiix> The actual response."  # noqa: SLF001
                assert indicator.display is True
                await pilot.pause()
                assert transcript.region.y < indicator.region.y
                assert indicator.region.y < composer_row.region.y

                # A subagent still inferring keeps it up after the parent stops.
                _inference("runtime_subagent_1", "start")
                _inference("runtime_agent_1", "done")
                assert indicator.display is True
                _inference("runtime_subagent_1", "done")
                assert indicator.display is False
                assert app._view._thinking_pulse is None  # noqa: SLF001

                # A run that ends without a matching "done" still clears it.
                _inference("runtime_agent_1", "start")
                assert indicator.display is True
                app.end_run()  # noqa: SLF001
                assert indicator.display is False
                assert not app._view._inferring_runtimes  # noqa: SLF001
                app._view.clear()  # noqa: SLF001

                # Delegation reads as a phrase, with identifiers spelled out.
                assert BaseView._describe_subagent(  # noqa: SLF001
                    "internet_research", "check_the_date"
                ) == "Subagent of internet research for check the date"
                assert BaseView._describe_subagent(  # noqa: SLF001
                    "internet_research", ""
                ) == "Subagent of internet research"
                assert BaseView._describe_subagent("", "") == "Subagent"  # noqa: SLF001

                # One delegation is one line that changes state, not two lines.
                started = {
                    "subagent_area": "internet_research",
                    "subagent_runtime_id": "runtime_subagent_inplace",
                    "task_name": "latest-openai-model",
                }
                subject = "Subagent of internet research for latest-openai-model"
                app._view._on_control_event(  # noqa: SLF001
                    {"type": "signal.subagent.started", "data": started}
                )
                running = app._conversation_history()  # noqa: SLF001
                assert f"run> {subject} is running..." in running
                app._view._on_control_event(  # noqa: SLF001
                    {"type": "signal.subagent.completed", "data": started}
                )
                settled = app._conversation_history()  # noqa: SLF001
                assert f"run> {subject} done." in settled
                assert "is running..." not in settled
                assert settled.count(subject) == 1
                settled_line = next(
                    line for line in transcript.lines if f"{subject} done." in line.text
                )
                assert any("green" in str(segment.style) for segment in settled_line)
                app._view.clear()  # noqa: SLF001

                create_request = {
                    "signature": "sig_workflow_create_tui",
                    "tool_name": "workflow_create",
                    "arguments": {
                        "title": "task",
                        "nodes": [{"node_id": "task1", "title": "task1"}],
                    },
                }
                app._view._on_control_event(  # noqa: SLF001
                    {"type": "signal.tool.call_requested", "data": create_request}
                )
                requested_history = app._conversation_history()  # noqa: SLF001
                assert "workflow create: task (running)" in requested_history
                assert "node_id" not in requested_history
                flow_payload = TaskFlowUpdated(
                    flow_id="wf_tui_flow",
                    name="task",
                    status="running",
                    revision=2,
                    module_id="workflow",
                    nodes=(
                        TaskFlowNode("task1", "task1", "succeeded"),
                        TaskFlowNode("task2", "task2", "running"),
                        TaskFlowNode("task3", "task3", "running"),
                        TaskFlowNode("task4", "task4", "pending"),
                    ),
                )
                app._view._on_event(  # noqa: SLF001
                    build_workflow_package(
                        InterfaceEndpoint.PortDataType.TASK_FLOW_UPDATED,
                        flow_payload,
                        source=Source.ORCHESTRATOR,
                        session_id=app._client.session_id,  # noqa: SLF001
                        final=False,
                    )
                )
                await pilot.pause()
                assert "task flow:" not in app._conversation_history()  # noqa: SLF001
                app._view._on_control_event(  # noqa: SLF001
                    {
                        "type": "signal.tool.completed",
                        "data": {
                            "signature": "sig_workflow_create_tui",
                            "tool_name": "workflow_create",
                        },
                    }
                )
                flow_index = next(  # noqa: SLF001
                    index
                    for index, entry in enumerate(app._view.transcript.plain_entries)
                    if entry.startswith("task flow:")
                )
                assert app._view.transcript.plain_entries[flow_index - 1] == (  # noqa: SLF001
                    "run> created workflow: task  wf_tui_flow"
                )
                assert "workflow create finished" not in (  # noqa: SLF001
                    app._conversation_history()
                )
                rendered_flow = app._view.transcript.entries[flow_index]  # noqa: SLF001
                assert rendered_flow.plain == (
                    "task flow:\n"
                    "  Done        task1\n"
                    "  Running...  task2\n"
                    "  Running...  task3\n"
                    "  Pending     task4"
                )
                flow_styles = [str(span.style).lower() for span in rendered_flow.spans]
                assert TASK_FLOW_DONE_STYLE.lower() in flow_styles
                assert TASK_FLOW_RUNNING_STYLE.lower() in flow_styles
                assert TASK_FLOW_PENDING_STYLE.lower() in flow_styles
                assert flow_styles.count("white") == 4

                updated_flow = TaskFlowUpdated(
                    flow_id="wf_tui_flow",
                    name="task",
                    status="running",
                    revision=2,
                    module_id="workflow",
                    nodes=(
                        TaskFlowNode("task1", "task1", "succeeded"),
                        TaskFlowNode("task2", "task2", "succeeded"),
                        TaskFlowNode("task3", "task3", "running"),
                        TaskFlowNode("task4", "task4", "pending"),
                    ),
                )
                app._view._on_event(  # noqa: SLF001
                    build_workflow_package(
                        InterfaceEndpoint.PortDataType.TASK_FLOW_UPDATED,
                        updated_flow,
                        source=Source.ORCHESTRATOR,
                        session_id=app._client.session_id,  # noqa: SLF001
                        final=False,
                    )
                )
                updated_history = app._conversation_history()  # noqa: SLF001
                assert updated_history.count("task flow:") == 1
                assert app._view.transcript.plain_entries[flow_index].count("Done") == 2  # noqa: SLF001

                memory_line = app.query_one("#memory-integration")
                original_progress = app._view._progress  # noqa: SLF001
                progress_styles: list[tuple[str, str]] = []

                def record_progress(text, style="", **kwargs):
                    progress_styles.append((text, style))
                    original_progress(text, style, **kwargs)

                app._view._progress = record_progress  # noqa: SLF001
                app._view._on_event(  # noqa: SLF001
                    build_workflow_package(
                        InterfaceEndpoint.PortDataType.MEMORY_INTEGRATION,
                        MemoryIntegration(status="started", lessons=2),
                        source=Source.ORCHESTRATOR,
                        session_id=app._client.session_id,  # noqa: SLF001
                        final=False,
                    )
                )
                await pilot.pause()
                assert memory_line.display
                assert str(memory_line.render()) == MEMORY_INTEGRATING_TEXT
                assert app._view._memory_pulse is not None  # noqa: SLF001
                app._view._on_event(  # noqa: SLF001
                    build_workflow_package(
                        InterfaceEndpoint.PortDataType.MEMORY_INTEGRATION,
                        MemoryIntegration(status="completed", lessons=2, stored=1),
                        source=Source.ORCHESTRATOR,
                        session_id=app._client.session_id,  # noqa: SLF001
                        final=False,
                    )
                )
                await pilot.pause()
                assert not memory_line.display
                assert app._view._memory_pulse is None  # noqa: SLF001
                # Pinned entries stay last, so the line lands just above them.
                assert f"run> {MEMORY_DONE_TEXT}" in app._view.transcript.plain_entries  # noqa: SLF001
                assert progress_styles == [(MEMORY_DONE_TEXT, MEMORY_DONE_STYLE)]
                app._view._progress = original_progress  # noqa: SLF001

                app._view._progress("processing transcript output", style="cyan")  # noqa: SLF001
                app._view._assistant("Processing summary output.")  # noqa: SLF001
                pinned_history = app._conversation_history()  # noqa: SLF001
                assert pinned_history.endswith(  # noqa: SLF001
                    app._view.transcript.plain_entries[-1]
                )
                assert app._view.transcript.plain_entries[-1].startswith("task flow:")  # noqa: SLF001
                assert pinned_history.index("processing transcript output") < (
                    pinned_history.rindex("task flow:")
                )
                assert pinned_history.index("Processing summary output.") < (
                    pinned_history.rindex("task flow:")
                )

                complete_node = {
                    "signature": "sig_workflow_complete_node_tui",
                    "tool_name": "workflow_complete_node",
                    "arguments": {
                        "workflow_id": "wf_tui_flow",
                        "node_id": "task2",
                        "attempt_id": "attempt_tui",
                        "outcome": "succeeded",
                        "summary": "The node acceptance criteria were met.",
                        "criteria": [
                            {"criterion": "The task completed.", "passed": True}
                        ],
                        "evidence": [],
                    },
                }
                history_before_completion = app._conversation_history()  # noqa: SLF001
                app._view._on_control_event(  # noqa: SLF001
                    {"type": "signal.tool.call_requested", "data": complete_node}
                )
                app._view._on_control_event(  # noqa: SLF001
                    {"type": "signal.tool.completed", "data": complete_node}
                )
                assert app._conversation_history() == history_before_completion  # noqa: SLF001

                app._view._on_control_event(  # noqa: SLF001
                    {
                        "type": "signal.tool.failed",
                        "data": {**complete_node, "error": "criterion failed"},
                    }
                )
                failed_completion_history = app._conversation_history()  # noqa: SLF001
                assert "workflow complete node failed: criterion failed" in (
                    failed_completion_history
                )
                assert failed_completion_history.endswith(  # noqa: SLF001
                    app._view.transcript.plain_entries[-1]
                )
                assert app._view.transcript.plain_entries[-1].startswith("task flow:")  # noqa: SLF001

                await _submit(app, pilot, "/runtime.list")
                # One: the session's agent (`D7`).
                await _wait_for(app, pilot, "runtime> 1 runtime(s):")
                assert "[agent] idle" in _transcript(app)
                # The tool runtime is the orchestrator's, not this session's
                # (`D7`), so a session's runtime list does not carry it.
                assert "[shell_execution]" not in _transcript(app)
                assert app._view.transcript.plain_entries[-1].startswith("task flow:")  # noqa: SLF001
                app._view.clear()  # noqa: SLF001

                app._view._assistant(  # noqa: SLF001
                    "A long assistant message should wrap beneath its prefix "
                    "instead of returning to column zero.\n"
                    "An explicit newline should use the same hanging indent."
                )
                await pilot.resize_terminal(42, 30)
                assistant_lines = [
                    line.text.rstrip()
                    for line in transcript.lines
                    if line.text.strip()
                ]
                assert assistant_lines[0].startswith("aiix> ")
                assert len(assistant_lines) >= 3
                assert all(line.startswith(" " * len("aiix> ")) for line in assistant_lines[1:])
                await pilot.resize_terminal(100, 30)
                app._view.clear()  # noqa: SLF001

                composer = app.query_one("#composer")
                assert not composer.cursor_blink
                driver = app._driver  # noqa: SLF001
                with patch.object(driver, "write", wraps=driver.write) as driver_write:
                    await pilot.resize_terminal(100, 30)
                    assert any(
                        call.args and HIDE_TERMINAL_CURSOR in call.args[0]
                        for call in driver_write.call_args_list
                    )

                first_shell = {
                    "signature": "sig_tool_live_shell_first",
                    "tool_name": "shell_command",
                    "arguments": {"command": "echo first"},
                }
                second_shell = {
                    "signature": "sig_tool_live_shell_second",
                    "tool_name": "shell_command",
                    "arguments": {"command": "echo second"},
                }
                pre_tool_text = "I will run both shell commands now."
                app._view._on_event(  # noqa: SLF001
                    build_workflow_package(
                        InterfaceEndpoint.PortDataType.AGENT_MESSAGE,
                        AgentMessage(
                            info_id="info_pre_tool",
                            content=pre_tool_text,
                            runtime_id="runtime_agent_test",
                        ),
                        source=Source.ORCHESTRATOR,
                    )
                )
                app._view._on_control_event(  # noqa: SLF001
                    {"type": "signal.tool.call_requested", "data": first_shell}
                )
                app._view._on_control_event(  # noqa: SLF001
                    {"type": "signal.tool.call_requested", "data": second_shell}
                )
                running_history = app._conversation_history()  # noqa: SLF001
                assert "terminal> echo first" in running_history
                assert "terminal> echo second" in running_history
                assert running_history.index(pre_tool_text) < running_history.index(
                    "terminal> echo first"
                )
                assert running_history.count("Running ...") == 2
                running_lines = [
                    line for line in transcript.lines if "Running ..." in line.text
                ]
                assert len(running_lines) == 2
                assert all(
                    any(
                        "bright_cyan" in str(segment.style)
                        for segment in line
                    )
                    for line in running_lines
                )
                app._view._on_control_event(  # noqa: SLF001
                    {"type": "signal.tool.completed", "data": first_shell}
                )
                partial_history = app._conversation_history()  # noqa: SLF001
                assert partial_history.count("Success") == 1
                assert partial_history.count("Running ...") == 1
                failed_shell = dict(second_shell, error="Unknown tool failure.")
                app._view._on_control_event(  # noqa: SLF001
                    {"type": "signal.tool.failed", "data": failed_shell}
                )
                failed_history = app._conversation_history()  # noqa: SLF001
                assert "Running ..." not in failed_history
                assert failed_history.count("Success") == 1
                assert failed_history.count("Failed: Unknown tool failure.") == 1
                assert failed_history.index("echo first") < failed_history.index("Success")
                assert failed_history.index("Success") < failed_history.index("echo second")
                assert failed_history.index("echo second") < failed_history.index("Failed:")
                detached_shell = {
                    "signature": "sig_detached_shell",
                    "tool_name": "shell_command",
                    "arguments": {"command": "echo detached", "mode": "job"},
                }
                app._view._on_control_event(  # noqa: SLF001
                    {"type": "signal.tool.call_requested", "data": detached_shell}
                )
                app._view._on_control_event(  # noqa: SLF001
                    {
                        "type": "signal.shell_job.started",
                        "data": {"signature": "sig_detached_shell"},
                    }
                )
                job_started_history = app._conversation_history()  # noqa: SLF001
                assert "terminal> echo detached" in job_started_history
                assert (
                    "terminal> Started the job sig_detached_shell"
                    in job_started_history
                )
                assert job_started_history.count("Success") == 1
                first_subagent = {
                    "subagent_area": "software_engineering",
                    "subagent_runtime_id": "runtime_subagent_first",
                    "task_name": "inspect runtime routing",
                }
                second_subagent = {
                    "subagent_area": "software_engineering",
                    "subagent_runtime_id": "runtime_subagent_second",
                    "task_name": "verify detached work",
                }
                start_subagent_tool = {
                    "signature": "sig_start_subagent",
                    "tool_name": "start_subagent",
                    "arguments": {
                        "subagent_area": "software_engineering",
                        "task_name": "inspect runtime routing",
                        "task": "Inspect the runtime routing implementation.",
                    },
                }
                app._view._on_control_event(  # noqa: SLF001
                    {
                        "type": "signal.tool.call_requested",
                        "data": start_subagent_tool,
                    }
                )
                app._view._on_control_event(  # noqa: SLF001
                    {
                        "type": "signal.tool.completed",
                        "data": start_subagent_tool,
                    }
                )
                assert "start subagent finished" not in app._conversation_history()
                app._view._on_control_event(  # noqa: SLF001
                    {"type": "signal.subagent.started", "data": first_subagent}
                )
                app._view._on_control_event(  # noqa: SLF001
                    {"type": "signal.subagent.started", "data": second_subagent}
                )
                first_line = (
                    "Subagent of software engineering for inspect runtime routing"
                )
                second_line = (
                    "Subagent of software engineering for verify detached work"
                )
                history = app._conversation_history()  # noqa: SLF001
                assert f"{first_line} is running..." in history
                assert f"{second_line} is running..." in history
                activity_status = status_widget.render()
                assert "1 shell job, 2 subagents" in str(activity_status)
                assert "ready" not in str(activity_status).lower()
                assert any(
                    "125, 211, 252" in repr(span.style)
                    for span in activity_status.spans
                ), activity_status.spans
                app._view._on_control_event(  # noqa: SLF001
                    {"type": "signal.subagent.completed", "data": first_subagent}
                )
                assert "1 shell job, 1 subagent" in str(status_widget.render())
                app._view._on_control_event(  # noqa: SLF001
                    {
                        "type": "signal.shell_job.completed",
                        "data": {
                            "signature": "sig_detached_shell",
                            "status": "succeeded",
                        },
                    }
                )
                assert "1 subagent" in str(status_widget.render())
                assert "shell job" not in str(status_widget.render())
                app._view._on_control_event(  # noqa: SLF001
                    {
                        "type": "signal.subagent.yielded",
                        "data": dict(
                            second_subagent,
                            summary="detached work handed to parent",
                        ),
                    }
                )
                assert "subagent" not in str(status_widget.render())
                # Yield settles the same line rather than adding a second one.
                yielded_history = app._conversation_history()  # noqa: SLF001
                assert (
                    f"{second_line} yielded: detached work handed to parent"
                    in yielded_history
                )
                assert f"{second_line} is running..." not in yielded_history
                assert yielded_history.count(second_line) == 1
                job_done_history = app._conversation_history()  # noqa: SLF001
                assert "terminal> Job sig_detached_shell is done." in job_done_history
                job_status_lines = [
                    line
                    for line in transcript.lines
                    if "sig_detached_shell" in line.text
                    and ("Started the job" in line.text or "is done" in line.text)
                ]
                assert len(job_status_lines) == 2
                assert all(
                    any("#fea62b" in str(segment.style).lower() for segment in line)
                    for line in job_status_lines
                )
                status_check = {
                    "signature": "sig_shell_job_status",
                    "tool_name": "shell_job_status",
                    "arguments": {"signature": "sig_job_example"},
                }
                app._view._on_control_event(  # noqa: SLF001
                    {"type": "signal.tool.call_requested", "data": status_check}
                )
                checking_history = app._conversation_history()  # noqa: SLF001
                assert (
                    'shell job "status": signature=sig_job_example (checking)'
                    in checking_history
                )
                assert (
                    'shell job "status": signature=sig_job_example (running)'
                    not in checking_history
                )
                app._view._on_control_event(  # noqa: SLF001
                    {
                        "type": "signal.tool.completed",
                        "data": dict(status_check, result_status="running"),
                    }
                )
                assert (  # noqa: SLF001
                    'shell job "status": running' in app._conversation_history()
                )
                wait_check = {
                    "signature": "sig_shell_job_wait",
                    "tool_name": "shell_job_wait",
                    "arguments": {
                        "signature": "sig_job_example",
                        "wait_seconds": 30,
                    },
                }
                app._view._on_control_event(  # noqa: SLF001
                    {"type": "signal.tool.call_requested", "data": wait_check}
                )
                assert (  # noqa: SLF001
                    'shell job "wait": signature=sig_job_example, '
                    "wait_seconds=30 (waiting)"
                    in app._conversation_history()
                )
                app._view._on_control_event(  # noqa: SLF001
                    {
                        "type": "signal.tool.completed",
                        "data": dict(wait_check, result_status="succeeded"),
                    }
                )
                assert (  # noqa: SLF001
                    'shell job "wait": succeeded' in app._conversation_history()
                )
                app._view.clear()  # noqa: SLF001
                composer.replace_text("copy from input")
                composer.action_select_all()
                with patch("aiix_tui.app.write_os_clipboard") as write_clipboard:
                    await pilot.press("ctrl+c")
                    write_clipboard.assert_called_once_with("copy from input")
                assert app.clipboard == "copy from input"

                title = app.query_one("#app-context", Static)
                title.update("Copyable title")
                app.screen.selections = {
                    title: Selection.from_offsets(Offset(0, 0), Offset(14, 0))
                }
                with patch("aiix_tui.app.write_os_clipboard") as write_clipboard:
                    await pilot.press("ctrl+c")
                    write_clipboard.assert_called_once_with("Copyable title")
                assert app.clipboard == "Copyable title"
                app.screen.selections = {}

                app._view.transcript.write(Text("copyable output"))  # noqa: SLF001
                output_selection = Selection.from_offsets(
                    Offset(0, 0), Offset(4, 0)
                )
                selected_output = transcript.get_selection(output_selection)
                assert selected_output is not None and selected_output[0]
                app.screen.selections = {transcript: output_selection}
                with patch("aiix_tui.app.write_os_clipboard") as write_clipboard:
                    await pilot.press("ctrl+c")
                    write_clipboard.assert_called_once_with(selected_output[0])
                assert app.clipboard == selected_output[0]
                app.screen.selections = {}

                app._view.clear()  # noqa: SLF001
                app._view.transcript.write(Text("select partial text"))  # noqa: SLF001
                await pilot.pause()
                await pilot.mouse_down(transcript, offset=(8, 0))
                await pilot._post_mouse_events(  # noqa: SLF001
                    [events.MouseMove],
                    transcript,
                    offset=(14, 0),
                    button=1,
                )
                await pilot.mouse_up(transcript, offset=(14, 0))
                assert app.screen.get_selected_text() == "partial"
                assert app.focused is composer
                selected_line = transcript.render_line(0)
                selection_style = app.screen.get_component_rich_style(
                    "screen--selection",
                    partial=True,
                )
                assert any(
                    segment.style is not None
                    and segment.style.bgcolor == selection_style.bgcolor
                    for segment in selected_line
                )
                with patch("aiix_tui.app.write_os_clipboard") as write_clipboard:
                    await pilot.press("ctrl+c")
                    write_clipboard.assert_called_once_with("partial")
                assert app.clipboard == "partial"
                await pilot.press("x", "y", "z")
                assert composer.text.endswith("xyz")
                app.screen.selections = {}

                composer.replace_text("/sec")
                await pilot.pause()
                hint = str(app.query_one("#assistant-hint", Static).render())
                assert "/secret" in hint
                assert "/secret.list" in hint
                composer.replace_text("draft")
                await pilot.press("escape")
                assert composer.text == "draft"
                await pilot.press("escape")
                assert composer.text == ""

                composer.replace_text("first line")
                await pilot.press("shift+enter")
                await pilot.pause()
                assert composer.text == "first line\n"
                assert composer_row.region.height == 4
                composer.insert("second line", maintain_selection_offset=False)
                await pilot.press("enter")
                await _wait_for(app, pilot, "Mock reply: first line")

                await pilot.press("up")
                assert composer.text == "first line\nsecond line"
                await pilot.press("escape")
                await pilot.press("escape")
                assert composer.text == ""

                await _submit(app, pilot, "/help")
                # /help lists first-level families only; the leaves under one are
                # reached with `<family> --help`.
                await _wait_for(app, pilot, "/secret --help")
                await pilot.press("up")
                assert composer.text == "/help"
                await pilot.press("up")
                assert composer.text == "first line\nsecond line"
                await pilot.press("escape")
                await pilot.press("escape")

                composer.replace_text("wrapped input " * 40)
                await pilot.pause()
                assert composer.virtual_size.height > 4
                assert composer_row.region.height == 6
                await pilot.press("escape")
                await pilot.press("escape")
                await pilot.pause()
                assert composer_row.region.height == 3

                await _submit(app, pilot, "/secret.list")
                await _wait_for(app, pilot, "claude_api_key")

                await _submit(app, pilot, "/model")
                await _wait_for(app, pilot, "Enter a model number to select it.")
                await _submit(app, pilot, "7")
                await _wait_for(app, pilot, "Model selected: claude-sonnet-4-6")
                assert "you> 7" not in _transcript(app)

                await _submit(app, pilot, "!python --version")
                await _wait_for(app, pilot, "[exit 0]")

                direct_command = (
                    '/core.tool_call.shell_command "echo TUI_DIRECT_TOOL"'
                )
                await _submit(app, pilot, direct_command)
                await _wait_for(app, pilot, f"you> {direct_command}")
                await _wait_for(app, pilot, "TUI_DIRECT_TOOL")

                history_path = (
                    Path(workspace) / "conversation history" / "current chat.txt"
                )
                expected_history = app._conversation_history()  # noqa: SLF001
                await _submit(
                    app,
                    pilot,
                    f'/debug.history.dump "{history_path}"',
                )
                await _wait_for(app, pilot, "Conversation history dumped to:")
                # Late output may land between the snapshot and the dump, so the
                # file must extend the earlier snapshot and be a prefix of the
                # settled history, without the dump's own completion line.
                dumped_history = history_path.read_text(encoding="utf-8")
                assert dumped_history.endswith("\n")
                dumped_history = dumped_history[:-1]
                assert dumped_history.startswith(expected_history)
                assert app._conversation_history().startswith(  # noqa: SLF001
                    dumped_history
                )
                assert "Conversation history dumped to:" not in dumped_history

                await _submit(app, pilot, "/secret.clear openai_api_key")
                for _ in range(100):
                    if app._active_interaction is not None:  # noqa: SLF001
                        break
                    await pilot.pause(0.05)
                assert app._active_interaction is not None  # noqa: SLF001
                options = app.query_one(
                    "#interaction-options",
                    InteractionOptionList,
                )
                assert options.highlighted == 1  # deny is the safe default
                assert str(options.get_option_at_index(0).prompt) == "   1. approve"
                assert str(options.get_option_at_index(1).prompt) == "-> 2. deny"
                await pilot.press("up")
                assert str(options.get_option_at_index(0).prompt) == "-> 1. approve"
                await pilot.press("down")
                await pilot.press("2")  # direct numeric selection
                await _wait_for(app, pilot, "Cancelled: secret.clear.")

                resolved_directions: list[tuple[str, str, str | None]] = []
                app._resolve_tool_confirmation = (  # type: ignore[method-assign]  # noqa: SLF001
                    lambda signature, decision, message=None: resolved_directions.append(
                        (signature, decision, message)
                    )
                )
                app._queue_interaction(  # noqa: SLF001
                    confirmation_interaction(
                        "sig_direction_test",
                        "Approve the shell command?",
                        include_other=True,
                    ),
                    "tool",
                )
                await pilot.pause()
                await pilot.press("3")
                assert app._awaiting_interaction_direction  # noqa: SLF001
                assert "Your direction:" in str(
                    app.query_one("#composer-question", Static).render()
                )
                composer.replace_text("Use a read-only command instead")
                composer.focus()
                await pilot.press("enter")
                assert resolved_directions == [
                    (
                        "sig_direction_test",
                        "reject",
                        "Use a read-only command instead",
                    )
                ]

                await _submit(app, pilot, "hello from tui")
                await _wait_for(app, pilot, "Mock reply: hello from tui")

                await _submit(app, pilot, "what's my python version?")
                await _wait_for(app, pilot, "terminal> python --version")
                await _wait_for(app, pilot, "Your Python version is")
                assert "run> stdout:" not in _transcript(app)

            assert app._orchestrator_thread is not None  # noqa: SLF001
            assert not app._orchestrator_thread.is_alive()  # noqa: SLF001
            assert runtime_registry is not None
            assert runtime_registry.protected_runtime_ids() == set()
            assert runtime_registry._notifier is None  # noqa: SLF001

        with tempfile.TemporaryDirectory() as interrupt_workspace:
            os.environ["AIIX_HOME"] = interrupt_workspace
            os.environ["AIIX_MODEL_BACKEND"] = "mock"
            os.environ["AIIX_MOCK_STREAM_COMMAND"] = (
                f'"{sys.executable}" -c "import time; time.sleep(4)"'
            )
            interrupt_app = AiixApp()
            async with interrupt_app.run_test() as pilot:
                for _ in range(100):
                    if interrupt_app._connected:
                        break
                    await pilot.pause(0.05)
                assert interrupt_app._connected, _transcript(interrupt_app)

                await _submit(interrupt_app, pilot, "run mock stream tool")
                await _wait_for(interrupt_app, pilot, "terminal>")
                assert interrupt_app._client.has_active_work(), _transcript(
                    interrupt_app
                )
                await pilot.press("escape")
                await _wait_for(
                    interrupt_app,
                    pilot,
                    "run interrupted",
                    timeout=10.0,
                )

        with tempfile.TemporaryDirectory() as termination_workspace:
            os.environ["AIIX_HOME"] = termination_workspace
            os.environ["AIIX_MODEL_BACKEND"] = "mock"
            os.environ["AIIX_MOCK_STREAM_COMMAND"] = (
                f'"{sys.executable}" -c "import time; time.sleep(20)"'
            )
            termination_app = AiixApp()
            termination_registry = None
            async with termination_app.run_test() as pilot:
                for _ in range(100):
                    if termination_app._connected:
                        break
                    await pilot.pause(0.05)
                assert termination_app._connected, _transcript(termination_app)
                assert termination_app._orchestrator.context is not None  # noqa: SLF001
                termination_registry = (  # noqa: SLF001
                    termination_app._orchestrator.context.runtime_registry
                )
                await _submit(termination_app, pilot, "run mock stream tool")
                await _wait_for(termination_app, pilot, "terminal>")
                assert termination_app._client.has_active_work()  # noqa: SLF001

            assert termination_app._orchestrator_thread is not None  # noqa: SLF001
            assert not termination_app._orchestrator_thread.is_alive()  # noqa: SLF001
            assert termination_registry is not None
            assert termination_registry.protected_runtime_ids() == set()
            assert termination_registry._notifier is None  # noqa: SLF001

        with tempfile.TemporaryDirectory() as load_workspace_text:
            load_workspace = Path(load_workspace_text)
            os.environ["AIIX_HOME"] = load_workspace_text
            os.environ["AIIX_MODEL_BACKEND"] = "mock"
            os.environ.pop("AIIX_MOCK_STREAM_COMMAND", None)
            _seed_session(
                load_workspace,
                session_id="sess_older",
                title="Older topic",
                updated_at="2026-01-01T10:00:00+00:00",
                user_message="older saved question",
                assistant_message="older saved answer",
            )
            _seed_session(
                load_workspace,
                session_id="sess_newer",
                title="Newer topic",
                updated_at="2026-02-01T10:00:00+00:00",
                user_message="newer saved question",
                assistant_message="newer saved answer",
            )

            load_app = AiixApp(load_session=True)
            async with load_app.run_test() as pilot:
                for _ in range(100):
                    if isinstance(load_app.screen, SessionPickerScreen):
                        break
                    await pilot.pause(0.05)
                assert isinstance(load_app.screen, SessionPickerScreen)
                options = await _picker_options(load_app, pilot)
                assert options.get_option_at_index(0).id == "sess_newer"
                assert options.get_option_at_index(1).id == "sess_older"
                assert options.highlighted == 0
                await pilot.press("down")
                assert options.highlighted == 1
                await pilot.press("up")
                assert options.highlighted == 0
                await pilot.press("down")
                await pilot.press("enter")

                for _ in range(100):
                    if load_app._connected:
                        break
                    await pilot.pause(0.05)
                assert load_app._connected
                assert load_app._client.session_id == "sess_older"
                assert load_app.client.session_engine == "normal_engine"
                await _wait_for(load_app, pilot, "you> older saved question")
                await _wait_for(load_app, pilot, "aiix> older saved answer")
                assert "session resumed:" not in _transcript(load_app)
                assert "Older topic" in str(
                    load_app.query_one("#app-context", Static).render()
                )

                await _submit(load_app, pilot, "continued after load")
                await _wait_for(load_app, pilot, "Mock reply: continued after load")

            saved = json.loads(
                (
                    load_workspace
                    / "sessions"
                    / "sess_older"
                    / "session.json"
                ).read_text(
                    encoding="utf-8"
                )
            )
            visible_messages = [
                (message["role"], message["content"])
                for message in saved["agents"][saved["main_runtime_id"]]["messages"]
                if message["origin"] in {"user", "agent"}
            ]
            assert visible_messages[-2:] == [
                ("user", "continued after load"),
                ("agent", "Mock reply: continued after load"),
            ]

        with tempfile.TemporaryDirectory() as command_workspace_text:
            command_workspace = Path(command_workspace_text)
            os.environ["AIIX_HOME"] = command_workspace_text
            os.environ["AIIX_MODEL_BACKEND"] = "mock"
            _seed_session(
                command_workspace,
                session_id="sess_command_only",
                title="Tool calls only",
                updated_at="2026-02-02T10:00:00+00:00",
                user_message=None,
                assistant_message=None,
                command_tool_calls=[
                    {
                        "command_call_id": "cmdtool_saved",
                        "source_runtime_id": "runtime_agent_main",
                        "tool_name": "start_subagent",
                        "arguments": {
                            "subagent_area": "software_engineering",
                            "task_name": "saved task",
                            "task": "inspect saved state",
                        },
                        "status": "completed",
                        "requested_at": "2026-02-02T09:59:59+00:00",
                        "completed_at": "2026-02-02T10:00:00+00:00",
                        "result": {
                            "tool_name": "start_subagent",
                            "success": True,
                            "return_code": None,
                            "output": {"runtime_id": "runtime_subagent_saved"},
                            "error": None,
                        },
                        "spawned_runtime_ids": ["runtime_subagent_saved"],
                    }
                ],
                extra_agents={
                    "runtime_subagent_saved": {
                        "area": "software_engineering",
                        "model": "gpt-4.1-mini",
                        "parent_runtime_id": "runtime_agent_main",
                        "task_name": "saved task",
                        "config": {},
                        "metadata": {
                            "conversation_status": {"last_turn_status": "completed"}
                        },
                        "messages": [
                            {
                                "sys": {
                                    "info_id": "info_saved_assistant",
                                    "parent_id": None,
                                },
                                "role": "agent",
                                "origin": "agent",
                                "kind": "message",
                                "content": "",
                                "created_at": "2026-02-02T09:59:59.200000+00:00",
                                "tool_calls": [
                                    {
                                        "sys": {
                                            "info_id": "info_saved_shell",
                                            "parent_id": "info_saved_assistant",
                                        },
                                        "name": "shell_command",
                                        "arguments": {"command": "echo saved"},
                                    }
                                ],
                            },
                            {
                                "sys": {
                                    "info_id": "info_saved_result",
                                    "parent_id": "info_saved_shell",
                                },
                                "role": "user",
                                "origin": "tool",
                                "kind": "tool_result",
                                "name": "shell_command",
                                "content": json.dumps(
                                    {
                                        "tool_name": "shell_command",
                                        "success": True,
                                        "return_code": 0,
                                        "output": {"stdout": "saved tool output"},
                                        "error": None,
                                    }
                                ),
                                "created_at": "2026-02-02T09:59:59.300000+00:00",
                                "tool_calls": [],
                            },
                            {
                                "sys": {
                                    "info_id": "info_saved_job_assistant",
                                    "parent_id": "info_saved_result",
                                },
                                "role": "agent",
                                "origin": "agent",
                                "kind": "message",
                                "content": "",
                                "created_at": "2026-02-02T09:59:59.305000+00:00",
                                "tool_calls": [
                                    {
                                        "sys": {
                                            "info_id": "sig_saved_job",
                                            "parent_id": "info_saved_job_assistant",
                                        },
                                        "name": "shell_command",
                                        "arguments": {
                                            "command": "echo saved job",
                                            "mode": "job",
                                        },
                                    }
                                ],
                            },
                            {
                                "sys": {
                                    "info_id": "info_saved_job_result",
                                    "parent_id": "sig_saved_job",
                                },
                                "role": "user",
                                "origin": "tool",
                                "kind": "tool_result",
                                "name": "shell_command",
                                "content": json.dumps(
                                    {
                                        "tool_name": "shell_command",
                                        "success": True,
                                        "output": {
                                            "signature": "sig_saved_job",
                                            "status": "running",
                                        },
                                    }
                                ),
                                "created_at": "2026-02-02T09:59:59.306000+00:00",
                                "tool_calls": [],
                            },
                            {
                                "sys": {
                                    "info_id": "info_job_completion_saved_job",
                                    "parent_id": "info_saved_job_result",
                                },
                                "role": "user",
                                "origin": "tool",
                                "kind": "message",
                                "name": None,
                                "content": "Detached shell job completion:\n"
                                + json.dumps(
                                    {
                                        "event": "detached_shell_job_completed",
                                        "signature": "sig_saved_job",
                                        "status": "succeeded",
                                    }
                                ),
                                "created_at": "2026-02-02T09:59:59.307000+00:00",
                                "tool_calls": [],
                            },
                            {
                                "sys": {
                                    "info_id": "info_saved_patch_assistant",
                                    "parent_id": "info_saved_result",
                                },
                                "role": "agent",
                                "origin": "agent",
                                "kind": "message",
                                "content": "",
                                "created_at": "2026-02-02T09:59:59.310000+00:00",
                                "tool_calls": [
                                    {
                                        "sys": {
                                            "info_id": "info_saved_patch",
                                            "parent_id": "info_saved_patch_assistant",
                                        },
                                        "name": "apply_patch",
                                        "arguments": {"patch": "saved patch"},
                                    }
                                ],
                            },
                            {
                                "sys": {
                                    "info_id": "info_saved_patch_result",
                                    "parent_id": "info_saved_patch",
                                },
                                "role": "user",
                                "origin": "tool",
                                "kind": "tool_result",
                                "name": "apply_patch",
                                "content": json.dumps(
                                    {
                                        "tool_name": "apply_patch",
                                        "success": False,
                                        "return_code": None,
                                        "output": {},
                                        "error": "saved failure",
                                    }
                                ),
                                "created_at": "2026-02-02T09:59:59.320000+00:00",
                                "tool_calls": [],
                            },
                        ],
                        "created_at": "2026-02-02T09:59:59.100000+00:00",
                        "updated_at": "2026-02-02T09:59:59.400000+00:00",
                    }
                },
            )

            command_app = AiixApp(load_session=True)
            async with command_app.run_test() as pilot:
                for _ in range(100):
                    if isinstance(command_app.screen, SessionPickerScreen):
                        break
                    await pilot.pause(0.05)
                assert isinstance(command_app.screen, SessionPickerScreen)
                await pilot.press("enter")
                for _ in range(100):
                    if command_app._connected:
                        break
                    await pilot.pause(0.05)
                assert command_app._connected
                assert command_app._client.session_id == "sess_command_only"
                await _wait_for(
                    command_app,
                    pilot,
                    "Subagent of software engineering for saved task done.",
                )
                replayed = command_app._conversation_history()  # noqa: SLF001
                assert (
                    "you> /core.tool_call.start_subagent "
                    '"software_engineering" "saved task" "inspect saved state"'
                    in replayed
                )
                assert "run> Subagent of software engineering for saved task done." in replayed
                assert "terminal> echo saved" in replayed
                assert "Success" in replayed
                assert "terminal> echo saved job" in replayed
                assert "terminal> Started the job sig_saved_job" in replayed
                assert "terminal> Job sig_saved_job is done." in replayed
                assert replayed.count("Success") == 1
                assert "Running ..." not in replayed
                assert "run>   apply patch failed: saved failure" in replayed
                # The delegation is one entry that settled in place, so it keeps
                # the position it was written at and appears exactly once.
                saved_subagent = "Subagent of software engineering for saved task"
                assert replayed.count(saved_subagent) == 1
                assert f"{saved_subagent} is running..." not in replayed
                assert replayed.index(saved_subagent) < replayed.index(
                    "terminal> echo saved"
                )
                replay_log = command_app.query_one("#transcript", RichLog)
                replay_lines = replay_log.lines

                def line_has_style(fragment: str, color: str) -> bool:
                    rendered_line = next(
                        line for line in replay_lines if fragment in line.text
                    )
                    return any(
                        color in str(segment.style) for segment in rendered_line
                    )

                assert line_has_style(f"{saved_subagent} done.", "green")
                assert line_has_style("Success", "green")
                assert line_has_style("Started the job sig_saved_job", "#fea62b")
                assert line_has_style("Job sig_saved_job is done", "#fea62b")
                assert line_has_style("apply patch failed", "red")

        with tempfile.TemporaryDirectory() as interrupted_workspace_text:
            interrupted_workspace = Path(interrupted_workspace_text)
            os.environ["AIIX_HOME"] = interrupted_workspace_text
            os.environ["AIIX_MODEL_BACKEND"] = "mock"
            _seed_session(
                interrupted_workspace,
                session_id="sess_interrupted",
                title="Interrupted topic",
                updated_at="2026-03-01T10:00:00+00:00",
                user_message="unfinished saved question",
                assistant_message=None,
                run_status="interrupted",
            )

            interrupted_app = AiixApp(load_session=True)
            async with interrupted_app.run_test() as pilot:
                for _ in range(100):
                    if isinstance(interrupted_app.screen, SessionPickerScreen):
                        break
                    await pilot.pause(0.05)
                assert isinstance(interrupted_app.screen, SessionPickerScreen)
                options = await _picker_options(interrupted_app, pilot)
                option_text = str(options.get_option_at_index(0).prompt)
                assert (
                    option_text
                    == " - Interrupted topic  :  2026-03-01 10:00:00"
                )
                await pilot.press("enter")

                for _ in range(100):
                    if interrupted_app._connected:
                        break
                    await pilot.pause(0.05)
                assert interrupted_app._connected
                await _wait_for(
                    interrupted_app,
                    pilot,
                    "you> unfinished saved question",
                )
                await _wait_for(interrupted_app, pilot, "sys> run interrupted")

        with tempfile.TemporaryDirectory() as empty_workspace:
            os.environ["AIIX_HOME"] = empty_workspace
            os.environ["AIIX_MODEL_BACKEND"] = "mock"
            empty_app = AiixApp(load_session=True)
            async with empty_app.run_test() as pilot:
                for _ in range(100):
                    if empty_app._connected:
                        break
                    await pilot.pause(0.05)
                assert empty_app._connected
                await _wait_for(
                    empty_app,
                    pilot,
                    "no saved sessions found; started a new session",
                )
    finally:
        if old_home is None:
            os.environ.pop("AIIX_HOME", None)
        else:
            os.environ["AIIX_HOME"] = old_home
        if old_backend is None:
            os.environ.pop("AIIX_MODEL_BACKEND", None)
        else:
            os.environ["AIIX_MODEL_BACKEND"] = old_backend
        if old_stream_command is None:
            os.environ.pop("AIIX_MOCK_STREAM_COMMAND", None)
        else:
            os.environ["AIIX_MOCK_STREAM_COMMAND"] = old_stream_command


class _EngineStubView(BaseView):
    """A registered view used only to observe engine-based view selection."""


async def _wait_connected(app: AiixApp, pilot) -> None:
    for _ in range(100):
        if app._connected:  # noqa: SLF001
            break
        await pilot.pause(0.05)
    assert app._connected, _transcript(app)  # noqa: SLF001


async def _run_engine_views() -> None:
    """The session's engine, reported by the backend, selects the output view."""

    engine = "topic_context_engine"
    assert view_class_for_engine(None) is BaseView
    assert view_class_for_engine("normal_engine") is BaseView
    old_home = os.environ.get("AIIX_HOME")
    old_backend = os.environ.get("AIIX_MODEL_BACKEND")
    previous = ENGINE_VIEWS.get(engine)
    ENGINE_VIEWS[engine] = _EngineStubView
    try:
        with tempfile.TemporaryDirectory() as workspace:
            os.environ["AIIX_HOME"] = workspace
            os.environ["AIIX_MODEL_BACKEND"] = "mock"

            # A new session created on the engine.
            app = AiixApp()
            app._config.session_config["engine"] = engine  # noqa: SLF001
            async with app.run_test() as pilot:
                await _wait_connected(app, pilot)
                assert app.client.session_engine == engine
                assert type(app._view) is _EngineStubView  # noqa: SLF001
                assert len(app.query("#output")) == 1
                assert app.query_one("#output") is app._view  # noqa: SLF001
                # The replacement sits where the base view was.
                layout = list(app.screen.children)
                assert layout.index(app._view) == layout.index(  # noqa: SLF001
                    app.query_one("#inspector")
                ) - 1
                assert app.query_one("#transcript", RichLog).parent is app._view  # noqa: SLF001
                app._view.render_system("rendered by the engine view")  # noqa: SLF001
                await pilot.pause()
                assert "sys> rendered by the engine view" in _transcript(app)
                assert (
                    app._conversation_history()  # noqa: SLF001
                    == "sys> rendered by the engine view"
                )

            # A resumed session reports the engine stored at its creation.
            _seed_session(
                Path(workspace),
                session_id="sess_topic",
                title="Topic session",
                updated_at="2099-01-01T00:00:00+00:00",
                user_message="topic question",
                assistant_message="topic answer",
                engine=engine,
            )
            load_app = AiixApp(load_session=True)
            async with load_app.run_test() as pilot:
                for _ in range(100):
                    if isinstance(load_app.screen, SessionPickerScreen):
                        break
                    await pilot.pause(0.05)
                assert isinstance(load_app.screen, SessionPickerScreen)
                for _ in range(100):
                    if load_app.screen.query("#session-options"):
                        break
                    await pilot.pause(0.05)
                options = load_app.screen.query_one("#session-options", SessionOptionList)
                assert options.get_option_at_index(0).id == "sess_topic"
                await pilot.press("enter")
                await _wait_connected(load_app, pilot)
                assert load_app.client.session_id == "sess_topic"
                assert load_app.client.session_engine == engine
                assert type(load_app._view) is _EngineStubView  # noqa: SLF001
                # The saved history is replayed into the engine's view.
                await _wait_for(load_app, pilot, "you> topic question")
                await _wait_for(load_app, pilot, "aiix> topic answer")
    finally:
        if previous is None:
            ENGINE_VIEWS.pop(engine, None)
        else:
            ENGINE_VIEWS[engine] = previous
        if old_home is None:
            os.environ.pop("AIIX_HOME", None)
        else:
            os.environ["AIIX_HOME"] = old_home
        if old_backend is None:
            os.environ.pop("AIIX_MODEL_BACKEND", None)
        else:
            os.environ["AIIX_MODEL_BACKEND"] = old_backend


if __name__ == "__main__":
    asyncio.run(_run())
    asyncio.run(_run_engine_views())
    print("TUI interface protocol checks passed.")
