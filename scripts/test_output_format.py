"""Verify the output formatting layer: console folds, CLI and TUI display paths.

Agent text is formatted only where it is drawn; history keeps the original.
"""

from __future__ import annotations

import io
import sys
from pathlib import Path
from types import SimpleNamespace

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

import aiix.bootstrap  # noqa: E402,F401  (resolves the runtime import cycle first)
from aiix.orchestration.event_contract import AgentMessage  # noqa: E402
from aiix.orchestration.ports import InterfaceEndpoint, PortPackage  # noqa: E402
from aiix_interface.output_format import (  # noqa: E402
    AGENT_TEXT_STEPS,
    CONSOLE_UNSUPPORTED_FOLDS,
    fold_console_unsupported,
    format_agent_text,
    format_text,
)

RAW = "OpenAI’s model is **GPT‑5** — thin space, zw​sp, a⇒b."
SHOWN = "OpenAI’s model is **GPT-5** — thin space, zwsp, a=>b."


def check(condition: bool, message: str) -> None:
    """Fail the script with a clear message."""

    if not condition:
        raise AssertionError(message)


def check_folds() -> None:
    """Unsupported characters fold to ASCII; supported typography is kept."""

    check(fold_console_unsupported(RAW) == SHOWN, fold_console_unsupported(RAW))
    check(format_agent_text(RAW) == SHOWN, "format_agent_text runs the fold step")
    check(format_agent_text(SHOWN) == SHOWN, "formatting is idempotent")
    for kept in ("’", "—", "–", "…", "→", " ", "°"):
        check(format_agent_text(kept) == kept, f"U+{ord(kept):04X} must be kept")
    for source, target in CONSOLE_UNSUPPORTED_FOLDS.items():
        check(all(ord(ch) < 128 or ch == "·" for ch in target), f"fold of U+{ord(source):04X}")
    check(fold_console_unsupported in AGENT_TEXT_STEPS, "fold is a default agent step")
    check(format_text("ab", (str.upper, lambda t: t + "!")) == "AB!", "steps run in order")


def check_cli() -> None:
    """The CLI prints formatted agent text but records the original in history."""

    from aiix_cli.renderer import CliRenderer

    stream = io.StringIO()
    renderer = CliRenderer(output_stream=stream)
    renderer.set_interactive(True)
    renderer.render_item(
        PortPackage(
            data_type=InterfaceEndpoint.PortDataType.AGENT_MESSAGE,
            data={"payload": AgentMessage(info_id="info_1", content=RAW)},
        )
    )
    check(f"aiix> {SHOWN}" in stream.getvalue(), stream.getvalue())
    check("‑" not in stream.getvalue(), "the CLI must not print U+2011")
    check(f"aiix> {RAW}" in renderer.conversation_history(), "CLI history keeps the original")


def check_tui() -> None:
    """The TUI draws formatted agent text but keeps the original plain copy."""

    from aiix_tui.transcript import Transcript
    from aiix_tui.views.base import BaseView

    written: list[object] = []
    transcript = Transcript(lambda: SimpleNamespace(write=written.append, clear=written.clear))
    BaseView._assistant(SimpleNamespace(transcript=transcript), RAW)
    check(transcript.history() == f"aiix> {RAW}", transcript.history())
    renderable = transcript.entries[-1]
    cells = [str(cell) for column in renderable.columns for cell in column.cells]
    check(SHOWN in cells, f"drawn body should be formatted: {cells}")


def main() -> int:
    check_folds()
    check_cli()
    check_tui()
    print("output formatting layer checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
