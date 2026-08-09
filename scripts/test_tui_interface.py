"""Headless smoke test for the TUI's shared InterfaceProtocol integration."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path

from textual.widgets import RichLog, Static

from aiix_tui import __version__
from aiix_tui.app import (
    AiixApp,
    ConfirmationScreen,
    SessionOptionList,
    SessionPickerScreen,
)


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


async def _submit(app: AiixApp, pilot, text: str) -> None:
    """Submit one line through the real Composer widget."""

    composer = app.query_one("#composer")
    composer.value = text
    composer.focus()
    await pilot.press("enter")


def _seed_session(
    workspace: Path,
    *,
    session_id: str,
    title: str,
    updated_at: str,
    user_message: str,
    assistant_message: str | None,
    run_status: str | None = None,
) -> None:
    """Write one complete resumable session fixture."""

    sessions_dir = workspace / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)
    session_config = {
        "model": "gpt-4.1-mini",
        "credential_name": "openai_api_key",
        "agent_category": "general_assistant",
        "instruction_names": ["core_identity", "reasoning_loop"],
        "user_system_prompt": "",
        "enable_session_memory": True,
        "enable_user_profile_memory": False,
        "enable_long_term_memory": False,
        "max_iterations": 8,
    }
    messages = [
        {
            "sys": {
                "info_id": f"info_{session_id}_user",
                "parent_id": None,
            },
            "role": "user",
            "content": user_message,
            "created_at": updated_at,
        }
    ]
    if assistant_message is not None:
        messages.append(
            {
                "sys": {
                    "info_id": f"info_{session_id}_assistant",
                    "parent_id": f"info_{session_id}_user",
                },
                "role": "assistant",
                "content": assistant_message,
                "created_at": updated_at,
            }
        )
    runs = []
    if run_status is not None:
        runs.append(
            {
                "run_id": f"run_{session_id}",
                "status": run_status,
                "started_at": updated_at,
                "finished_at": updated_at,
            }
        )
    payload = {
        "schema_version": 3,
        "session_id": session_id,
        "title": title,
        "status": "idle",
        "updated_at": updated_at,
        "main_agent_id": "agent_main",
        "agents": {
            "agent_main": {
                "agent_id": "agent_main",
                "agent_type": "main",
                "workspace": str(workspace),
                "model": "gpt-4.1-mini",
                "adapter_type": "openai",
                "credential_name": "openai_api_key",
                "appended_message": None,
                "parent_agent_id": None,
                "task_name": None,
                "config": session_config,
                "metadata": {},
                "messages": messages,
                "runs": runs,
                "created_at": updated_at,
                "updated_at": updated_at,
            }
        },
        "session_metadata": {},
        "recovery_payload": {},
    }
    (sessions_dir / f"{session_id}.json").write_text(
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
            async with app.run_test() as pilot:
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
                assert app.BINDINGS == []
                assert not app._bindings.key_to_bindings  # noqa: SLF001

                for _ in range(100):
                    if app._connected:
                        break
                    await pilot.pause(0.05)
                assert app._connected, _transcript(app)

                composer = app.query_one("#composer")
                composer.value = "/sec"
                await pilot.pause()
                hint = str(app.query_one("#assistant-hint", Static).render())
                assert "/secret" in hint
                assert "/secret.list" in hint
                composer.value = "draft"
                await pilot.press("escape")
                assert composer.value == "draft"
                await pilot.press("escape")
                assert composer.value == ""

                composer.value = "first line"
                await pilot.press("shift+enter")
                await pilot.pause()
                assert composer.value == "first line\n"
                assert composer_row.region.height == 4
                composer.insert("second line", maintain_selection_offset=False)
                await pilot.press("enter")
                await _wait_for(app, pilot, "Mock reply: first line")

                await pilot.press("up")
                assert composer.value == "first line\nsecond line"
                await pilot.press("escape")
                await pilot.press("escape")
                assert composer.value == ""

                await _submit(app, pilot, "/help")
                await _wait_for(app, pilot, "/secret.list")
                await pilot.press("up")
                assert composer.value == "/help"
                await pilot.press("up")
                assert composer.value == "first line\nsecond line"
                await pilot.press("escape")
                await pilot.press("escape")

                composer.value = "wrapped input " * 40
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
                await _submit(app, pilot, "2")
                await _wait_for(app, pilot, "Model selected: claude-sonnet-4-6")
                assert "you> 2" not in _transcript(app)

                await _submit(app, pilot, "!python --version")
                await _wait_for(app, pilot, "[exit 0]")

                await _submit(app, pilot, "/secret.clear openai_api_key")
                for _ in range(100):
                    if isinstance(app.screen, ConfirmationScreen):
                        break
                    await pilot.pause(0.05)
                assert isinstance(app.screen, ConfirmationScreen)
                await pilot.press("enter")  # "No" is focused by default.
                await _wait_for(app, pilot, "Cancelled: secret.clear.")

                await _submit(app, pilot, "hello from tui")
                await _wait_for(app, pilot, "Mock reply: hello from tui")

                await _submit(app, pilot, "what's my python version?")
                await _wait_for(app, pilot, "run> shell: python --version")
                await _wait_for(app, pilot, "Your Python version is")
                assert "run> stdout:" not in _transcript(app)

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
                await _wait_for(interrupt_app, pilot, "run> shell:")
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
                options = load_app.screen.query_one(
                    "#session-options",
                    SessionOptionList,
                )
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
                await _wait_for(load_app, pilot, "you> older saved question")
                await _wait_for(load_app, pilot, "aiix> older saved answer")
                await _wait_for(load_app, pilot, "session resumed: sess_older")
                assert "Older topic" in str(
                    load_app.query_one("#app-context", Static).render()
                )

                await _submit(load_app, pilot, "continued after load")
                await _wait_for(load_app, pilot, "Mock reply: continued after load")

            saved = json.loads(
                (load_workspace / "sessions" / "sess_older.json").read_text(
                    encoding="utf-8"
                )
            )
            visible_messages = [
                (message["role"], message["content"])
                for message in saved["agents"][saved["main_agent_id"]]["messages"]
                if message["role"] in {"user", "assistant"}
            ]
            assert visible_messages[-2:] == [
                ("user", "continued after load"),
                ("assistant", "Mock reply: continued after load"),
            ]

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
                options = interrupted_app.screen.query_one(
                    "#session-options",
                    SessionOptionList,
                )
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


if __name__ == "__main__":
    asyncio.run(_run())
    print("TUI interface protocol checks passed.")
