"""Run the manual-confirmation replay through the real headless TUI."""

from __future__ import annotations

import asyncio
from pathlib import Path

from textual.widgets import RichLog

from aiix_test.replay_runner import ReplayRunner
from aiix_tui.app import AiixApp, InteractionOptionList


REPO_ROOT = Path(__file__).resolve().parents[1]
REPLAY_PATH = REPO_ROOT / "tests" / "replays" / "user-interaction.json"


def _transcript(app: AiixApp) -> str:
    """Return the visible transcript as plain text."""

    return "\n".join(line.text for line in app.query_one("#transcript", RichLog).lines)


async def _run() -> None:
    """Wait for the replay request, choose Others, and submit direction."""

    replay = ReplayRunner(REPLAY_PATH)
    assert replay.has_manual_confirmations
    assert replay.requires_manual_confirmation("sig_manual_user_interaction")
    replay.mock_agent.stop()

    app = AiixApp(replay_path=REPLAY_PATH)
    async with app.run_test() as pilot:
        for _ in range(200):
            if app._active_interaction is not None:  # noqa: SLF001
                break
            await pilot.pause(0.05)
        assert app._active_interaction is not None, _transcript(app)  # noqa: SLF001
        interaction = app._active_interaction.interaction  # noqa: SLF001
        assert interaction.interaction_id == "sig_manual_user_interaction"
        assert interaction.prompt == "Approve the shell command?"

        options = app.query_one("#interaction-options", InteractionOptionList)
        assert [
            str(options.get_option_at_index(index).prompt)
            for index in range(options.option_count)
        ] == [
            "   1. approve",
            "-> 2. deny",
            "   3. others",
        ]

        await pilot.press("3")
        assert app._awaiting_interaction_direction  # noqa: SLF001
        composer = app.query_one("#composer")
        composer.replace_text("Use a read-only alternative instead")
        composer.focus()
        await pilot.press("enter")

        for _ in range(200):
            if app._replay_finished:  # noqa: SLF001
                break
            await pilot.pause(0.05)
        transcript = _transcript(app)
        diagnostics = {
            "active_interaction": app._active_interaction,  # noqa: SLF001
            "awaiting_direction": app._awaiting_interaction_direction,  # noqa: SLF001
            "remaining": app._replay.mock_agent.remaining(),  # noqa: SLF001
            "consumed": app._replay.mock_agent.consumed_count("main"),  # noqa: SLF001
        }
        assert app._replay_finished, f"{diagnostics}\n{transcript}"  # noqa: SLF001
        assert "you> Use a read-only alternative instead" in transcript
        assert "User rejected the tool call request." in transcript
        assert "failed: Use a read-only alternative instead" not in transcript
        assert "The manual interaction was resolved" in transcript
        # The command itself is displayed once; rejection must prevent a second
        # occurrence from command stdout.
        assert transcript.count("USER_INTERACTION_REPLAY") == 1


def main() -> int:
    """Execute the async Textual test."""

    asyncio.run(_run())
    print("manual replay user interaction checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
