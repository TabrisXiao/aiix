"""aiix TUI wrapper over the shared interface protocol and typed port packages.

The widgets in this module own presentation and frontend directives. Parsing,
slash commands, terminal commands, secret continuations, correlation, and typed
backend requests are provided by ``aiix_interface``. The orchestrator and TUI run
in one process and communicate through addressed ports plus an inbound ``EventBus``.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import tempfile
import threading
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from rich.control import Control
from rich.segment import Segment
from rich.table import Table
from rich.text import Text
from textual import events, work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Container, Horizontal
from textual.geometry import Size
from textual.message import Message
from textual.screen import ModalScreen
from textual.selection import Selection
from textual.strip import Strip
from textual.timer import Timer
from textual.theme import Theme
from textual.widgets import Label, OptionList, RichLog, Static, TextArea
from textual.widgets.option_list import Option

from aiix.bootstrap import build_orchestrator
from aiix.orchestration.event_contract import Source, TaskFlowUpdated
from aiix.orchestration.ports import InterfaceEndpoint, PortPackage
from aiix_tui import __version__
from aiix_interface import (
    EventBus,
    GatewayClient,
    InputKind,
    InterfaceConfig,
    InterfaceProtocol,
    InterfaceResponse,
    InteractionOption,
    RenderNotice,
    UserInteraction,
    confirmation_interaction,
)

# Two ESC presses within this many seconds clear the input box.
DOUBLE_ESCAPE_SECONDS = 0.5
MAX_COMPOSER_LINES = 4
HIDE_TERMINAL_CURSOR = Control.show_cursor(False).segment.text
TERMINAL_PREFIX = "terminal> "
SHELL_JOB_STATUS_STYLE = "bold #FEA62B"
THINKING_STYLE = "bold #8B949E"
THINKING_TEXT = "aiix is thinking ..."
# The indicator breathes rather than blinks: a slow fade in and out reads as
# "still working" without the twitch of a hard on/off blink.
THINKING_PULSE_SECONDS = 1.1
THINKING_DIM_OPACITY = 0.35
# Subagent lessons being filed into memory: a glowing line pinned like the
# thinking indicator, then a green line in the history once filing finishes.
MEMORY_INTEGRATING_TEXT = "learnt some lessons and integrating them into memory..."
MEMORY_INTEGRATING_STYLE = "bold #C084FC"
MEMORY_DONE_TEXT = "Memory integration done."
MEMORY_DONE_STYLE = "bold #3FB950"
MEMORY_PULSE_SECONDS = 0.7
MEMORY_DIM_OPACITY = 0.45
ACTIVITY_STATUS_STYLE = "bold #7DD3FC"
TASK_FLOW_DONE_STYLE = "bold #2E8B57"
TASK_FLOW_RUNNING_STYLE = "bold blink #FEA62B"
TASK_FLOW_PENDING_STYLE = "#7DD3FC"
REPLAY_MODEL_LABEL = "MOCK"

# App-wide Textual colors. CSS variables such as `$panel`, `$accent`, and
# `$surface` resolve from this theme, so the palette can be adjusted here without
# editing each widget rule.
AIIX_THEME = Theme(
    name="aiix",
    primary="#0178D4",
    secondary="#004578",
    warning="#FEA62B",
    error="#B93C5B",
    success="#4EBF71",
    accent="#FEA62B",
    foreground="#E0E0E0",
    background="#090909",
    surface="#090909",
    panel="#1C9FDC",
    boost="#090909",
    dark=True,
)


def _read_via_command(command: list[str]) -> str | None:
    """Read clipboard text from an external command, or None if unavailable."""

    try:
        result = subprocess.run(command, capture_output=True, timeout=2)
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    return result.stdout.decode("utf-8", errors="replace")


def _read_windows_clipboard() -> str | None:
    """Read Unicode text from the Windows clipboard via the Win32 API."""

    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        cf_unicode_text = 13

        user32.OpenClipboard.argtypes = [wintypes.HWND]
        user32.OpenClipboard.restype = wintypes.BOOL
        user32.GetClipboardData.argtypes = [wintypes.UINT]
        user32.GetClipboardData.restype = wintypes.HANDLE
        user32.CloseClipboard.restype = wintypes.BOOL
        kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
        kernel32.GlobalLock.restype = wintypes.LPVOID
        kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
        kernel32.GlobalUnlock.restype = wintypes.BOOL

        opened = False
        for _ in range(10):
            if user32.OpenClipboard(None):
                opened = True
                break
            time.sleep(0.01)
        if not opened:
            return None

        try:
            handle = user32.GetClipboardData(cf_unicode_text)
            if not handle:
                return None
            pointer = kernel32.GlobalLock(handle)
            if not pointer:
                return None
            try:
                return ctypes.c_wchar_p(pointer).value
            finally:
                kernel32.GlobalUnlock(handle)
        finally:
            user32.CloseClipboard()
    except Exception:
        return None


def read_os_clipboard() -> str | None:
    """Best-effort read of the operating-system clipboard as text."""

    if sys.platform == "win32":
        return _read_windows_clipboard()
    if sys.platform == "darwin":
        return _read_via_command(["pbpaste"])
    for command in (
        ["wl-paste", "--no-newline"],
        ["xclip", "-selection", "clipboard", "-o"],
        ["xsel", "-b", "-o"],
    ):
        text = _read_via_command(command)
        if text is not None:
            return text
    return None


def write_os_clipboard(text: str) -> bool:
    """Best-effort write of Unicode text to the operating-system clipboard."""

    if not text:
        return False
    try:
        import pyperclip

        pyperclip.copy(text)
        return True
    except Exception:  # noqa: BLE001 - clipboard support must never break the UI
        return False


class SelectableRichLog(RichLog):
    """RichLog that exposes its rendered lines to Textual text selection."""

    can_focus = False

    def render_line(self, y: int) -> Strip:
        """Render one line with selectable offsets and visible selection style."""

        scroll_x, scroll_y = self.scroll_offset
        content_y = scroll_y + y
        line = super().render_line(y)
        selection = self.text_selection
        if selection is not None:
            span = selection.get_span(content_y)
            if span is not None:
                start, end = span
                if end == -1:
                    end = scroll_x + line.cell_length
                visible_start = max(0, start - scroll_x)
                visible_end = min(line.cell_length, end - scroll_x)
                if visible_end > visible_start:
                    selection_style = self.screen.get_component_rich_style(
                        "screen--selection",
                        partial=True,
                    )
                    selected = line.crop(visible_start, visible_end)
                    selected = Strip(
                        Segment.apply_style(
                            selected,
                            post_style=selection_style,
                        ),
                        selected.cell_length,
                    )
                    line = Strip.join(
                        (
                            line.crop(0, visible_start),
                            selected,
                            line.crop(visible_end),
                        )
                    )
        return line.apply_offsets(scroll_x, content_y)

    def get_selection(self, selection: Selection) -> tuple[str, str] | None:
        """Extract selected text from the log's virtual rendered lines."""

        text = "\n".join(line.text for line in self.lines)
        return selection.extract(text), "\n"


class Composer(TextArea):
    """Wrapped multiline input with submission history and run interruption."""

    @dataclass
    class Submitted(Message):
        """Posted when Enter submits the current composer contents."""

        composer: "Composer"
        value: str

        @property
        def control(self) -> "Composer":
            """Return the composer that submitted the value."""

            return self.composer

    @dataclass
    class HeightChanged(Message):
        """Posted when wrapping changes the desired visible line count."""

        composer: "Composer"
        lines: int

    _last_escape_time: float = 0.0

    def __init__(self, **kwargs: Any) -> None:
        """Create a compact editor and initialize submitted-input history."""

        super().__init__(
            soft_wrap=True,
            show_line_numbers=False,
            highlight_cursor_line=False,
            compact=True,
            **kwargs,
        )
        # This controls Textual's painted editor caret, not the physical terminal
        # cursor. Keep the editor caret visible but steady.
        self.cursor_blink = False
        self._submitted_history: list[str] = []
        self._history_index: int | None = None
        self._history_draft = ""

    def replace_text(self, text: str) -> None:
        """Replace the editor contents and move the caret to the end."""

        self.load_text(text)
        lines = text.splitlines() or [""]
        self.move_cursor((len(lines) - 1, len(lines[-1])))

    def on_key(self, event: events.Key) -> None:
        """Implement the TUI's complete composer key contract."""

        if event.key == "enter":
            self.post_message(self.Submitted(self, self.text))
            event.stop()
            event.prevent_default()
            return
        if event.key == "shift+enter":
            self._history_index = None
            self.insert("\n", maintain_selection_offset=False)
            event.stop()
            event.prevent_default()
            return
        if event.key == "up":
            self._show_previous_input()
            event.stop()
            event.prevent_default()
            return
        if event.key != "escape":
            self._history_index = None
            return

        interrupt = getattr(self.app, "interrupt_from_escape", None)
        if callable(interrupt) and interrupt():
            self._last_escape_time = 0.0
            event.stop()
            event.prevent_default()
            return
        now = time.monotonic()
        if now - self._last_escape_time <= DOUBLE_ESCAPE_SECONDS:
            self.replace_text("")
            self._last_escape_time = 0.0
        else:
            self._last_escape_time = now
        event.stop()
        event.prevent_default()

    def remember(self, value: str) -> None:
        """Record one submitted command or conversation for Up-key retrieval."""

        if value:
            self._submitted_history.append(value)
        self._history_index = None
        self._history_draft = ""

    def _show_previous_input(self) -> None:
        """Replace the editor text with the previous submitted input."""

        if not self._submitted_history:
            return
        if self._history_index is None:
            self._history_draft = self.text
            self._history_index = len(self._submitted_history) - 1
        elif self._history_index > 0:
            self._history_index -= 1
        self.replace_text(self._submitted_history[self._history_index])

    def watch_virtual_size(self, size: Size) -> None:
        """Request between one and four visible lines as wrapping changes."""

        if self.is_mounted:
            lines = max(1, min(MAX_COMPOSER_LINES, size.height))
            self.post_message(self.HeightChanged(self, lines))

    def _insert_pasted_text(self, text: str) -> None:
        """Insert clipboard text at the cursor, preserving newlines."""

        start, end = self.selection
        self.replace(text, start, end, maintain_selection_offset=False)

    def action_paste(self) -> None:
        """Handle Ctrl+V by pasting from the operating-system clipboard."""

        text = read_os_clipboard()
        if text:
            self._insert_pasted_text(text)

    def _on_paste(self, event: events.Paste) -> None:
        """Insert the entire pasted text with newlines normalized to spaces."""

        if event.text:
            self._insert_pasted_text(event.text)
        event.prevent_default()
        event.stop()


class SessionOptionList(OptionList, inherit_bindings=False):
    """Session choices limited to the requested picker keys."""

    BINDINGS = [
        ("up", "cursor_up", "Previous"),
        ("down", "cursor_down", "Next"),
        ("enter", "select", "Load"),
    ]


class InteractionOptionList(OptionList, inherit_bindings=False):
    """Inline numbered choices with an arrow marking the current selection."""

    BINDINGS = [
        ("up", "cursor_up", "Previous"),
        ("down", "cursor_down", "Next"),
        ("enter", "select", "Choose"),
        ("escape", "select_default", "Cancel"),
    ]

    def __init__(self, **kwargs: Any) -> None:
        """Create an initially empty picker populated for each request."""

        super().__init__(markup=False, compact=True, **kwargs)
        self._interaction: UserInteraction | None = None

    def show_interaction(self, interaction: UserInteraction) -> None:
        """Replace the picker contents and highlight its safe default."""

        self._interaction = interaction
        default_index = next(
            (
                index
                for index, option in enumerate(interaction.options)
                if option.value == interaction.default
            ),
            0,
        )
        self.set_options(
            Option("", id=option.value) for option in interaction.options
        )
        self.highlighted = default_index
        self.refresh_markers()

    def refresh_markers(self) -> None:
        """Keep the visible arrow synchronized with the highlighted option."""

        if self._interaction is None:
            return
        highlighted = self.highlighted if self.highlighted is not None else 0
        for index, line in enumerate(self._interaction.numbered_lines(highlighted)):
            self.replace_option_prompt_at_index(index, line)

    def on_key(self, event: events.Key) -> None:
        """Select options directly with their one-based number keys."""

        if self._interaction is None or not event.key.isdecimal():
            return
        option = self._interaction.option_for_number(event.key)
        if option is None:
            return
        self.highlighted = self._interaction.options.index(option)
        self.action_select()
        event.stop()
        event.prevent_default()

    def action_select_default(self) -> None:
        """Choose the safe declared default when Escape is pressed."""

        if self._interaction is None:
            return
        default = self._interaction.default
        index = next(
            (
                index
                for index, option in enumerate(self._interaction.options)
                if option.value == default
            ),
            0,
        )
        self.highlighted = index
        self.action_select()


class SessionPickerScreen(ModalScreen[str | None], inherit_bindings=False):
    """Choose one durable session before the normal TUI becomes interactive."""

    CSS = """
    SessionPickerScreen {
        align: center middle;
        background: $background 70%;
    }
    #session-picker-dialog {
        width: 90%;
        max-width: 110;
        height: 80%;
        max-height: 30;
        padding: 1 2;
        border: round $accent;
        background: $surface;
    }
    #session-picker-title {
        height: 2;
        text-style: bold;
        color: $accent;
    }
    #session-options {
        height: 1fr;
        margin: 1 0;
    }
    #session-picker-help {
        height: 1;
        color: $text-muted;
    }
    """

    BINDINGS = [("escape", "cancel", "New session")]

    def __init__(self, sessions: list[dict[str, Any]]) -> None:
        """Store already-ranked summaries returned by the gateway."""

        super().__init__()
        self._sessions = sessions

    def compose(self) -> ComposeResult:
        """Render the newest session first in a keyboard-driven option list."""

        options = [
            Option(self._format_summary(session), id=str(session["session_id"]))
            for session in self._sessions
        ]
        with Container(id="session-picker-dialog"):
            yield Label("Resume a session", id="session-picker-title")
            yield SessionOptionList(*options, id="session-options", markup=False)
            yield Label(
                "Up/Down move  Enter load  Esc start new session",
                id="session-picker-help",
            )

    def on_mount(self) -> None:
        """Focus and highlight the newest session."""

        options = self.query_one("#session-options", SessionOptionList)
        options.highlighted = 0
        options.focus()

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        """Return the stable identifier of the selected session."""

        if event.option.id:
            self.dismiss(str(event.option.id))

    def action_cancel(self) -> None:
        """Cancel loading and let startup create a fresh session."""

        self.dismiss(None)

    @staticmethod
    def _format_summary(session: dict[str, Any]) -> str:
        """Build the requested name-and-last-edit picker row."""

        title = str(session.get("title") or "Untitled session").replace("\n", " ")
        updated = str(session.get("updated_at") or "unknown time")
        updated = updated.replace("T", " ")[:19]
        return f" - {title}  :  {updated}"


@dataclass(slots=True)
class _PendingTuiInteraction:
    """Bind a presentation-neutral request to its frontend resolution route."""

    interaction: UserInteraction
    source: str


class AiixApp(App[None], inherit_bindings=False):
    """One-session chat UI composed with the reusable interface protocol."""

    TITLE = "aiix"
    ENABLE_COMMAND_PALETTE = False

    CSS = """
    Screen {
        layout: vertical;
    }
    #app-header {
        width: 1fr;
        height: 3;
        background: $boost;
        border-bottom: solid $accent;
    }
    #app-brand {
        width: 12;
        height: 1fr;
        content-align: center middle;
        border-right: solid $panel;
        color: $accent;
        text-style: bold;
    }
    #app-context {
        width: 1fr;
        height: 1fr;
        padding: 0 1;
        content-align: left middle;
        color: $text-muted;
        overflow: hidden hidden;
    }
    #app-version {
        width: auto;
        min-width: 10;
        height: 1fr;
        padding: 0 2;
        content-align: right middle;
        color: $text-muted;
    }
    #transcript {
        height: 1fr;
        padding: 0 1;
        background: $surface;
    }
    #thinking {
        width: 1fr;
        height: 1;
        padding: 0 1;
        background: $surface;
        display: none;
    }

    #memory-integration {
        width: 1fr;
        height: 1;
        padding: 0 1;
        background: $surface;
        display: none;
    }
    #inspector {
        height: 12;
        padding: 0 1;
        border: round $accent;
        color: $text-muted;
        display: none;
    }
    #interaction-panel {
        width: 1fr;
        height: auto;
        min-height: 5;
        padding: 0 2;
        border-top: solid $panel;
        border-bottom: solid $panel;
        background: $surface;
        display: none;
    }
    #interaction-question {
        width: 1fr;
        height: auto;
        color: $text;
        text-style: bold;
    }
    #interaction-options {
        width: 1fr;
        height: 3;
        border: none;
        background: transparent;
    }
    #composer-question {
        width: 1fr;
        height: 1;
        padding: 0 2;
        color: $text;
        background: $surface;
        display: none;
    }
    #composer-row {
        width: 1fr;
        height: 3;
        background: $surface;
        border-top: solid $panel;
        border-bottom: solid $panel;
    }
    #composer-prompt {
        width: 3;
        height: 1fr;
        content-align: center middle;
        color: $accent;
        text-style: bold;
    }
    #composer {
        width: 1fr;
        height: 1fr;
        padding: 0 1;
        border: none;
        background: transparent;
    }
    #assistant-bar {
        width: 1fr;
        height: 3;
        background: $boost;
    }
    #status {
        width: 1fr;
        height: 1fr;
        padding: 0 1;
        content-align: left middle;
        color: $text-muted;
    }
    #assistant-hint {
        width: auto;
        max-width: 55%;
        height: 1fr;
        padding: 0 1;
        content-align: right middle;
        color: $text-disabled;
    }
    """

    BINDINGS = [
        Binding(
            "ctrl+c",
            "copy",
            "Copy",
            show=False,
            priority=True,
        )
    ]

    def __init__(
        self,
        api_key: str | None = None,
        *,
        load_session: bool = False,
        replay_path: Path | str | None = None,
        memory_path: Path | str | None = None,
    ) -> None:
        """Compose the shared interface stack with an optional key override."""

        super().__init__()
        self.register_theme(AIIX_THEME)
        self.theme = AIIX_THEME.name
        if load_session and replay_path is not None:
            raise ValueError("A replay cannot also load an existing session.")
        if memory_path is not None and replay_path is not None:
            raise ValueError("A replay runs isolated and cannot load a memory file.")
        self._replay = None
        self._replay_workspace: tempfile.TemporaryDirectory[str] | None = None
        if replay_path is not None:
            from aiix_test.replay_runner import ReplayRunner

            self._replay = ReplayRunner(replay_path)
            self._replay_workspace = tempfile.TemporaryDirectory(
                prefix="aiix-replay-"
            )
            self._config = self._replay.prepare_config(
                Path(self._replay_workspace.name)
            )
        else:
            self._config = InterfaceConfig.load(api_key=api_key)
        self._bus = EventBus()
        self._orchestrator, _ = build_orchestrator(
            bus=self._bus,
            model_gateway=(
                self._replay.mock_agent if self._replay is not None else None
            ),
            memory_path=Path(memory_path) if memory_path is not None else None,
        )
        self._history_lock = threading.Lock()
        self._history_entries: list[str] = []
        self._transcript_entries: list[Any] = []
        self._transcript_entry_indices: dict[str, int] = {}
        self._pinned_transcript_entry_ids: set[str] = set()
        self._workflow_create_signatures: set[str] = set()
        self._pending_task_flows: dict[str, TaskFlowUpdated] = {}
        self._client = GatewayClient(
            self._config,
            self._bus,
            core_tool_service=self._orchestrator,
        )
        self._protocol = InterfaceProtocol(
            self._client,
            history_provider=self._conversation_history,
        )
        self._orchestrator_thread: threading.Thread | None = None
        self._stop_output = threading.Event()
        self._protocol_lock = threading.RLock()
        self._connected = False
        self._run_state = "connecting"
        self._conv_status: dict[str, Any] | None = None
        self._active_shell_jobs: set[str] = set()
        self._active_subagents: set[str] = set()
        # Subject phrase and starting indent per delegated runtime, so the line
        # written at start can be rewritten in place when the child settles.
        self._subagent_lines: dict[str, tuple[str, int]] = {}
        # Every runtime with a model call in flight, main agent and subagents
        # alike, so the indicator survives a parent that is only waiting.
        self._inferring_runtimes: set[str] = set()
        self._thinking_pulse: Timer | None = None
        self._thinking_dim = False
        self._memory_pulse: Timer | None = None
        self._memory_dim = False
        self._interaction_queue: deque[_PendingTuiInteraction] = deque()
        self._active_interaction: _PendingTuiInteraction | None = None
        self._awaiting_interaction_direction = False
        self._composer_draft = ""
        self._composer_placeholder = ""
        self._composer_was_disabled = False
        self._session_title: str | None = None
        self._agent_area: str | None = None
        self._progress_indent = 0
        self._load_session = load_session
        self._session_choice_ready = threading.Event()
        self._selected_session_id: str | None = None
        self._startup_notice: str | None = None
        self._replay_finished = False

    def compose(self) -> ComposeResult:
        """Lay out the header, history, input row, and assistant status bar."""

        with Horizontal(id="app-header"):
            yield Static("aiix", id="app-brand")
            yield Static("starting session...", id="app-context")
            yield Static(f"v{__version__}", id="app-version")
        yield SelectableRichLog(id="transcript", wrap=True, markup=False)
        # Pinned under the transcript rather than written into it: the log is
        # append-only, so an entry inside it cannot both stay last and pulse.
        yield Static("", id="thinking")
        yield Static("", id="memory-integration")
        yield SelectableRichLog(id="inspector", wrap=True, markup=False)
        with Container(id="interaction-panel"):
            yield Static("", id="interaction-question")
            yield InteractionOptionList(id="interaction-options")
        yield Static("", id="composer-question")
        with Horizontal(id="composer-row"):
            yield Static(">", id="composer-prompt")
            yield Composer(
                id="composer",
                placeholder="Connecting to backend...",
                disabled=True,
            )
        with Horizontal(id="assistant-bar"):
            yield Static("connecting...", id="status")
            yield Static("Enter send  Esc Esc clear", id="assistant-hint")

    def copy_to_clipboard(self, text: str) -> None:
        """Copy through Textual and the native OS clipboard when available."""

        super().copy_to_clipboard(text)
        write_os_clipboard(text)

    def action_copy(self) -> None:
        """Copy selected composer, transcript, inspector, or header text."""

        focused = self.focused
        selected_text = self.screen.get_selected_text()
        if not selected_text and isinstance(focused, TextArea):
            selected_text = focused.selected_text
        if selected_text:
            self.copy_to_clipboard(selected_text)

    def on_mount(self) -> None:
        """Label the panels and establish the shared in-process session."""

        self.query_one("#inspector", RichLog).border_title = "event inspector"
        self._connect()

    def on_resize(self, event: events.Resize) -> None:
        """Keep the physical terminal cursor hidden after a window resize.

        Textual hides the terminal cursor when it enters application mode, but
        some terminals—most notably Windows Terminal—restore it while resizing.
        Reassert the application-mode cursor state immediately and once more
        after Textual completes the resize redraw.
        """

        self._hide_terminal_cursor()
        self.call_after_refresh(self._hide_terminal_cursor)
        self.call_after_refresh(self._rerender_transcript)

    def on_key(self, event: events.Key) -> None:
        """Let Q close only a completed, read-only replay session."""

        if self._replay_finished and event.key.lower() == "q":
            event.stop()
            event.prevent_default()
            self.exit()

    def _hide_terminal_cursor(self) -> None:
        """Send the terminal control sequence that hides its physical cursor."""

        driver = getattr(self, "_driver", None)
        if driver is not None:
            driver.write(HIDE_TERMINAL_CURSOR)

    def on_composer_submitted(self, event: Composer.Submitted) -> None:
        """Give one submitted multiline value to the shared interface protocol."""

        if not self._connected:
            return
        content = event.value.strip()
        if not content:
            return
        if self._awaiting_interaction_direction:
            event.composer.replace_text("")
            self._resolve_interaction_direction(content)
            return
        event.composer.remember(content)
        event.composer.replace_text("")

        parsed = self._protocol.parse_input(content)
        is_chat = (
            parsed.kind is InputKind.CONVERSATION
            and not (
                self._protocol.awaiting_model_selection
                and not parsed.escaped
            )
        )
        is_direct_tool_call = (
            parsed.kind is InputKind.INTERNAL_COMMAND
            and parsed.command_name.startswith("core.tool_call.")
        )
        if is_chat or is_direct_tool_call:
            self._user(parsed.content if is_chat else content)
        if is_chat:
            if not self._client.has_active_work():
                self._begin_run()
        self._handle_input(content)

    def on_text_area_changed(self, event: TextArea.Changed) -> None:
        """Show safe, contextual input help in the assistant bar."""

        if event.text_area.id == "composer":
            self._refresh_assistant_hint(event.text_area.text)

    def on_composer_height_changed(self, event: Composer.HeightChanged) -> None:
        """Resize the composer row to show at most four wrapped content lines."""

        self.query_one("#composer-row", Horizontal).styles.height = event.lines + 2

    def _open_session_picker(self, sessions: list[dict[str, Any]]) -> None:
        """Present durable sessions and continue startup from the callback."""

        self.push_screen(SessionPickerScreen(sessions), self._on_session_picked)

    def _on_session_picked(self, session_id: str | None) -> None:
        """Return the modal selection to the connection worker."""

        self._selected_session_id = session_id
        self._session_choice_ready.set()

    def on_option_list_option_highlighted(
        self,
        event: OptionList.OptionHighlighted,
    ) -> None:
        """Move the inline arrow whenever the interaction highlight changes."""

        if isinstance(event.option_list, InteractionOptionList):
            event.option_list.refresh_markers()

    def on_option_list_option_selected(
        self,
        event: OptionList.OptionSelected,
    ) -> None:
        """Resolve one inline choice or switch the composer to direction input."""

        if not isinstance(event.option_list, InteractionOptionList):
            return
        pending = self._active_interaction
        if pending is None or event.option.id is None:
            return
        option = pending.interaction.option_for_value(str(event.option.id))
        if option is None:
            return
        if option.requires_direction:
            self._begin_interaction_direction()
        else:
            self._complete_interaction(option)

    def _queue_interaction(self, interaction: UserInteraction, source: str) -> None:
        """Serialize user requests so only one owns the input panel at a time."""

        self._interaction_queue.append(_PendingTuiInteraction(interaction, source))
        if self._active_interaction is None:
            self._show_next_interaction()

    def _show_next_interaction(self) -> None:
        """Replace the normal composer with the next queued option picker."""

        if not self._interaction_queue:
            return
        self._active_interaction = self._interaction_queue.popleft()
        interaction = self._active_interaction.interaction
        composer = self.query_one("#composer", Composer)
        self._composer_draft = composer.text
        self._composer_placeholder = str(composer.placeholder or "")
        self._composer_was_disabled = composer.disabled
        composer.replace_text("")
        self.query_one("#composer-row", Horizontal).styles.display = "none"
        self.query_one("#composer-question", Static).styles.display = "none"
        panel = self.query_one("#interaction-panel", Container)
        panel.styles.display = "block"
        self.query_one("#interaction-question", Static).update(interaction.prompt)
        options = self.query_one("#interaction-options", InteractionOptionList)
        options.styles.height = len(interaction.options)
        options.show_interaction(interaction)
        options.focus()
        self.query_one("#assistant-hint", Static).update(
            "Up/Down choose  Enter select  Number select  Esc deny"
        )

    def _begin_interaction_direction(self) -> None:
        """Change the input region from choices to free-form direction entry."""

        pending = self._active_interaction
        if pending is None:
            return
        self._awaiting_interaction_direction = True
        self.query_one("#interaction-panel", Container).styles.display = "none"
        question = self.query_one("#composer-question", Static)
        question.update(pending.interaction.direction_prompt)
        question.styles.display = "block"
        self.query_one("#composer-row", Horizontal).styles.display = "block"
        composer = self.query_one("#composer", Composer)
        composer.disabled = False
        composer.placeholder = "Type your direction and press Enter"
        composer.focus()
        self.query_one("#assistant-hint", Static).update("Enter submit direction")

    def _resolve_interaction_direction(self, direction: str) -> None:
        """Submit free-form direction through the active option's normal route."""

        pending = self._active_interaction
        if pending is None:
            return
        option = next(
            (
                candidate
                for candidate in pending.interaction.options
                if candidate.requires_direction
            ),
            None,
        )
        if option is not None:
            self._complete_interaction(option, direction)

    def _complete_interaction(
        self,
        option: InteractionOption,
        direction: str | None = None,
    ) -> None:
        """Restore the composer and dispatch the selected answer."""

        pending = self._active_interaction
        if pending is None:
            return
        self._active_interaction = None
        self._awaiting_interaction_direction = False
        self.query_one("#interaction-panel", Container).styles.display = "none"
        self.query_one("#composer-question", Static).styles.display = "none"
        self.query_one("#composer-row", Horizontal).styles.display = "block"
        composer = self.query_one("#composer", Composer)
        composer.placeholder = self._composer_placeholder
        composer.replace_text(self._composer_draft)
        composer.disabled = self._composer_was_disabled
        if not composer.disabled:
            composer.focus()

        if pending.source == "protocol":
            self._resolve_confirmation(
                pending.interaction.interaction_id,
                option.value == "approve",
            )
        else:
            if direction:
                self._user(direction)
            decision = "approve" if option.value == "approve" else "reject"
            self._resolve_tool_confirmation(
                pending.interaction.interaction_id,
                decision,
                direction,
            )
        if self._interaction_queue:
            self._show_next_interaction()
        else:
            self._refresh_assistant_hint(composer.text)

    def interrupt_from_escape(self) -> bool:
        """Interrupt active work for Composer and report whether Escape was used."""

        if not self._connected or not self._client.has_active_work():
            return False
        self._handle_input("/stop")
        return True

    @work(thread=True, group="connection", exclusive=True)
    def _connect(self) -> None:
        """Start the orchestrator, complete startup, then drain this app's inbox."""

        try:
            self._config.ensure_workspace()
            self._orchestrator_thread = threading.Thread(
                target=self._orchestrator.run_forever,
                name="aiix-orchestrator",
                daemon=True,
            )
            self._orchestrator_thread.start()
            # A port of its own first: attaching hands the orchestrator this app's
            # inbox, which is the only place replies can arrive.
            self._client.attach()
            self._client.init_workspace()
            restored: dict[str, Any] | None = None
            if self._load_session:
                sessions = self._client.list_sessions()
                if sessions:
                    self.call_from_thread(self._open_session_picker, sessions)
                    while not self._session_choice_ready.wait(0.1):
                        if self._stop_output.is_set():
                            return
                    if self._stop_output.is_set():
                        return
                    if self._selected_session_id:
                        restored = self._client.resume_session(self._selected_session_id)
                        session_id = str(restored["session_id"])
                    else:
                        self._startup_notice = (
                            "session loading cancelled; started a new session"
                        )
                        session_id = self._client.create_session()
                else:
                    self._startup_notice = "no saved sessions found; started a new session"
                    session_id = self._client.create_session()
            else:
                session_id = self._client.create_session(
                    workspace=(
                        str(self._replay.agent_workspace)
                        if self._replay is not None
                        else None
                    )
                )
            secret_status = self._client.refresh_secret_status()
        except Exception as exc:  # noqa: BLE001 - surface startup failures in the UI
            self.call_from_thread(self._error, f"could not start backend: {exc}")
            self._bus.close_input()
            return

        self.call_from_thread(self._on_connected, session_id, secret_status, restored)
        if self._replay is not None:
            try:
                self._run_automatic_replay()
            except Exception as exc:  # noqa: BLE001 - keep the TUI available for inspection
                self.call_from_thread(self._error, f"replay failed: {exc}")
            finally:
                self.call_from_thread(self._finish_automatic_replay)
        while not self._stop_output.is_set():
            item = self._client.inbox.poll(timeout=0.15)
            if item is not None:
                self._consume_output_item(item)

    def _run_automatic_replay(self) -> None:
        """Feed the replay script while remaining this frontend's only inbox reader."""

        assert self._replay is not None
        deadline = time.monotonic() + max(
            300.0 if self._replay.has_manual_confirmations else 30.0,
            self._config.drain_timeout,
        )
        for action in self._replay.actions:
            self.call_from_thread(self._render_replay_input, action)
            target = self._replay.submit_action(self._client, action)
            self._wait_for_replay(
                lambda: self._replay.mock_agent.consumed_count("main") >= target,
                deadline,
                f"main response {target}",
            )
            if self._replay.main_checkpoint_closes_turn(target):
                self._wait_for_replay(
                    lambda: (
                        not self._client.has_active_work()
                        and not self._orchestrator.has_active_run(
                            self._client.session_id
                        )
                    ),
                    deadline,
                    f"turn completion at main response {target}",
                )
        self._wait_for_replay(
            lambda: not any(self._replay.mock_agent.remaining().values()),
            deadline,
            "all scripted model responses",
        )
        self._wait_for_replay(
            lambda: (
                not self._client.has_active_work()
                and not self._orchestrator.has_active_run(self._client.session_id)
            ),
            deadline,
            "frontend and agent completion",
        )
        while True:
            item = self._client.inbox.poll(timeout=0)
            if item is None:
                break
            self._consume_replay_output(item)
        self._replay.mock_agent.assert_consumed()
        self.call_from_thread(self._system, "replay completed")

    def _wait_for_replay(self, predicate, deadline: float, description: str) -> None:
        """Consume and render replay output until one deterministic checkpoint."""

        while time.monotonic() < deadline and not self._stop_output.is_set():
            item = self._client.inbox.poll(
                timeout=min(0.05, max(0.0, deadline - time.monotonic()))
            )
            if item is not None:
                self._consume_replay_output(item)
            if predicate():
                return
        raise TimeoutError(f"Timed out waiting for replay {description}.")

    def _consume_replay_output(self, item: PortPackage | RenderNotice) -> None:
        """Apply automatic confirmations before the ordinary TUI output path.

        A replay call marked ``manual`` deliberately remains pending; its ordinary
        output path opens the same inline interaction picker as a live run.
        """

        if isinstance(item, PortPackage) and self._replay is not None:
            self._replay.apply_recorded_confirmation(self._client, item)
        self._consume_output_item(item)

    def _render_replay_input(self, action: dict[str, Any]) -> None:
        """Show the recorded frontend input before submitting it to the backend."""

        kind = str(action.get("kind") or "")
        if kind == "message":
            self._user(str(action.get("content") or ""))
            if not self._client.has_active_work():
                self._begin_run()
            return
        tool_name = str(action.get("tool_name") or "tool")
        arguments = action.get("arguments", {})
        self._user(
            f"/core.tool_call.{tool_name} "
            + json.dumps(arguments, ensure_ascii=False, sort_keys=True)
        )

    def _finish_automatic_replay(self) -> None:
        """Leave the completed scripted session open for read-only inspection."""

        self._replay_finished = True
        composer = self.query_one("#composer", Composer)
        composer.placeholder = "Replay finished. Press Q to exit."
        composer.disabled = True

    @work(thread=True, group="interface")
    def _handle_input(self, content: str) -> None:
        """Execute one input without blocking Textual's event loop."""

        try:
            with self._protocol_lock:
                response = self._protocol.handle_input(content)
            self.call_from_thread(self._handle_directive, response)
        except Exception as exc:  # noqa: BLE001 - keep frontend failures visible
            self.call_from_thread(self._error, f"interface command failed: {exc}")

    @work(thread=True, group="interface")
    def _resolve_confirmation(self, confirmation_id: str, accepted: bool) -> None:
        """Return a modal answer to the pending protocol continuation."""

        with self._protocol_lock:
            response = self._protocol.resolve_confirmation(confirmation_id, accepted)
        self.call_from_thread(self._handle_directive, response)

    @work(thread=True, group="tool-confirmation")
    def _resolve_tool_confirmation(
        self,
        signature: str,
        decision: str,
        rejection_reason: str | None = None,
    ) -> None:
        """Send an inline tool decision through the backend event contract."""

        try:
            self._client.confirm_tool(signature, decision, rejection_reason)
        except Exception as exc:  # noqa: BLE001
            self.call_from_thread(self._error, f"tool confirmation failed: {exc}")

    def on_unmount(self) -> None:
        """Tell the orchestrator to terminate all runtimes before TUI teardown."""

        was_connected = self._connected
        self._connected = False
        self._stop_output.set()
        self._session_choice_ready.set()
        if self._replay is not None:
            self._replay.mock_agent.stop()
        if was_connected:
            try:
                self._client.terminate_orchestrator()
            except Exception:  # noqa: BLE001 - shutdown must retain a local fallback
                self._bus.close_input()
        else:
            self._bus.close_input()
        if self._orchestrator_thread is not None:
            self._orchestrator_thread.join(timeout=10)
        if self._replay_workspace is not None:
            self._replay_workspace.cleanup()

    def _consume_output_item(self, item: PortPackage | RenderNotice) -> None:
        """Track, apply protocol output policy, and schedule one visible item."""

        if isinstance(item, PortPackage):
            self._client.note_output(item)
        filtered = self._protocol.filter_output_item(item)
        if filtered is not None:
            self.call_from_thread(self._render_output_item, filtered)

    # --- Output rendering (main Textual thread) -----------------------------

    def _render_output_item(self, item: PortPackage | RenderNotice) -> None:
        """Render one typed backend event or frontend-local notice."""

        if isinstance(item, PortPackage):
            self._inspect("event", item.to_dict())
            self._on_event(item)
            return

        if item.kind == "request" and isinstance(item.payload, PortPackage):
            self._inspect("request", item.payload.to_dict())
        elif item.kind == "input" and isinstance(item.payload, dict):
            role = str(item.payload.get("role") or "user")
            content = str(item.payload.get("content") or "")
            if role == "assistant":
                self._assistant(content)
            else:
                self._user(content)
        elif item.kind == "response" and isinstance(item.payload, dict):
            self._render_interface_response(item.payload)
        elif item.kind == "system":
            self._system(str(item.payload or ""))
        elif item.kind == "closed":
            self._error("backend connection closed")

    def _on_event(self, event: PortPackage) -> None:
        """Route one typed workflow package to history or session chrome."""

        if event.data_type is InterfaceEndpoint.PortDataType.TASK_FLOW_UPDATED:
            if event.session_id and event.session_id != self._client.session_id:
                return
            if isinstance(event.payload, TaskFlowUpdated):
                if self._workflow_create_signatures:
                    self._pending_task_flows[event.payload.flow_id] = event.payload
                else:
                    self._render_task_flow(event.payload)
            return
        if event.data_type is InterfaceEndpoint.PortDataType.STREAM_CHUNK:
            self._on_stream_chunk(event)
            return
        if event.data_type is InterfaceEndpoint.PortDataType.RUN_RESPONSE:
            content = str(getattr(event.payload, "content", "") or "")
            mode = str(getattr(event.payload, "mode", "final"))
            if mode == "interrupted":
                suffix = f": {content}" if content else ""
                self._system(f"run interrupted{suffix}")
            elif mode != "yielded" or content:
                self._assistant(content)
            if not self._client.has_active_work():
                self._end_run()
            return
        if event.data_type is InterfaceEndpoint.PortDataType.AGENT_MESSAGE:
            content = str(getattr(event.payload, "content", "") or "")
            if content:
                if event.source is Source.SUBAGENT:
                    self._progress(f"subagent: {content}", style="cyan")
                else:
                    self._assistant(content)
            return
        # A refusal is a handshake with `status="busy"`, not a type of its own.
        if (
            event.data_type is InterfaceEndpoint.PortDataType.ACCEPTED
            and getattr(event.payload, "status", None) == "busy"
        ):
            self._system("the previous message is still running; use /stop to interrupt it")
            return
        if event.data_type is InterfaceEndpoint.PortDataType.ERROR:
            message = str(getattr(event.payload, "message", "Unknown backend error."))
            self._error(message)
            if not self._client.has_active_work():
                self._end_run()
            return
        serialized = event.to_dict()
        self._on_control_event(
            {
                "type": serialized["data_type"],
                "data": serialized["data"].get("payload", {}),
            }
        )

    def _render_interface_response(self, response: dict[str, Any]) -> None:
        """Render one structured result produced by ``InterfaceProtocol``."""

        if response.get("kind") == "conversation":
            return
        if response.get("directive") == "interact":
            return
        if response.get("kind") == "terminal_command":
            data = response.get("data")
            data = data if isinstance(data, dict) else {}
            stdout = str(data.get("stdout", "") or "")
            stderr = str(data.get("stderr", "") or "")
            if stdout:
                self._write_transcript(Text(stdout.rstrip("\r\n")))
            if stderr:
                self._write_transcript(
                    Text(stderr.rstrip("\r\n"), style="red")
                )
            self._system(f"[exit {data.get('return_code')}]")
            return

        message = response.get("message")
        message = message if isinstance(message, dict) else {}
        text = str(message.get("text", "") or "")
        if not text:
            return
        if message.get("role") == "error":
            self._error(text)
            status = response.get("status")
            if isinstance(status, dict) and status.get("code") == "SEND_FAILED":
                self._end_run()
        else:
            self._system(text)
            data = response.get("data")
            if isinstance(data, dict) and data.get("model"):
                self._refresh_status()

    def _handle_directive(self, response: InterfaceResponse) -> None:
        """Honor an explicit frontend action from the protocol result."""

        composer = self.query_one("#composer", Composer)
        self._refresh_assistant_hint(composer.text)
        if response.directive == "quit":
            self.exit()
            return
        if response.directive == "clear":
            self._clear_interface()
            return
        if response.directive != "interact":
            return

        raw_interaction = response.data.get("interaction")
        try:
            interaction = UserInteraction.from_dict(raw_interaction)
        except ValueError:
            self._resolve_confirmation("", False)
            return
        self._queue_interaction(interaction, "protocol")

    def _on_control_event(self, message: dict[str, Any]) -> None:
        """Route a non-terminal contract event to status or main history."""

        message_type = str(message.get("type", ""))
        data = message.get("data")
        if not isinstance(data, dict):
            data = {}

        if message_type == "signal.run.status":
            self._set_run_state(self._describe_run_status(str(data.get("status", ""))))
            return
        if message_type == "signal.agent.inference":
            runtime_id = str(data.get("runtime_id") or "unknown")
            phase = str(data.get("phase") or "")
            if phase == "start":
                self._inferring_runtimes.add(runtime_id)
                self._set_run_state("thinking...")
            elif phase == "done":
                self._inferring_runtimes.discard(runtime_id)
            self._refresh_thinking()
            return
        if message_type == "signal.memory.integration":
            status = str(data.get("status") or "")
            if status == "started":
                self._start_memory_integration()
            elif status == "completed":
                self._stop_memory_integration()
                self._progress(MEMORY_DONE_TEXT, style=MEMORY_DONE_STYLE)
            elif status == "timed_out":
                self._stop_memory_integration()
                self._system("memory integration is still finishing in the background")
            return
        if message_type == "signal.session.updated":
            self._apply_session_update(data)
            return
        if message_type == "info.runtime.catalog":
            runtimes = data.get("runtimes")
            items = runtimes if isinstance(runtimes, (list, tuple)) else ()
            if not items:
                self._runtime_message("no runtimes found")
                return
            self._runtime_message(f"{len(items)} runtime(s):")
            for state in items:
                if isinstance(state, dict):
                    self._runtime_message(self._format_runtime_state(state))
            return
        if message_type == "info.runtime.status":
            state = data.get("runtime")
            if isinstance(state, dict):
                self._runtime_message(self._format_runtime_state(state))
            return
        if message_type == "signal.orchestrator.status":
            self._render_orchestrator_status(data)
            return
        if message_type == "signal.runtime.control":
            action = str(data.get("action") or "control")
            runtime_id = str(data.get("runtime_id") or "runtime")
            status = str(data.get("status") or "unknown")
            accepted = bool(data.get("accepted", True))
            detail = str(data.get("message") or "")
            suffix = f" {detail}" if detail else ""
            outcome = action if accepted else f"{action} rejected"
            self._runtime_message(
                f"{outcome} {runtime_id}: {status}.{suffix}".rstrip()
            )
            return
        if message_type == "signal.runtime.subscription":
            runtime_id = str(data.get("runtime_id") or "all")
            action = "watching" if bool(data.get("enabled")) else "stopped watching"
            self._runtime_message(f"{action} {runtime_id}")
            return
        if message_type == "signal.runtime.updated":
            state = data.get("runtime")
            if isinstance(state, dict):
                self._runtime_message("updated " + self._format_runtime_state(state))
            return
        if message_type == "signal.tool.call_requested":
            label, detail = self._describe_tool(data)
            tool_name = str(data.get("tool_name") or "")
            if tool_name == "workflow_create":
                signature = str(data.get("signature") or "").strip()
                if signature:
                    self._workflow_create_signatures.add(signature)
            if tool_name == "workflow_complete_node":
                self._set_run_state("updating workflow...")
                return
            if tool_name == "start_subagent":
                # The tool acknowledgement means only that delegation was admitted.
                # The child lifecycle signal below has the area and task name and
                # is the one useful line to show in the transcript.
                self._set_run_state("starting subagent...")
                return
            description = f"{label}: {detail}".rstrip(": ")
            requires_confirmation = bool(data.get("requires_confirmation"))
            if label == "shell":
                self._write_prefixed_transcript(
                    TERMINAL_PREFIX,
                    detail,
                    prefix_style="bold cyan",
                )
                self._set_shell_status(
                    data,
                    "Waiting for approval ..." if requires_confirmation else "Running ...",
                    style="bold yellow" if requires_confirmation else "bold bright_cyan",
                )
            else:
                state = (
                    "waiting for approval"
                    if requires_confirmation
                    else "checking"
                    if tool_name == "shell_job_status"
                    else "waiting"
                    if tool_name == "shell_job_wait"
                    else "running"
                )
                self._progress(f"{description} ({state})", style="yellow" if requires_confirmation else "cyan")
            if requires_confirmation:
                signature = str(data.get("signature") or "")
                manual_replay_confirmation = (
                    self._replay is not None
                    and self._replay.requires_manual_confirmation(signature)
                )
                if self._replay is None or manual_replay_confirmation:
                    self._set_run_state(f"waiting to approve {label}...")
                    prompt = (
                        "Approve the shell command?"
                        if tool_name == "shell_command"
                        else f"Approve {description or label}?"
                    )
                    self._queue_interaction(
                        confirmation_interaction(
                            signature,
                            prompt,
                            include_other=True,
                            candidates=(
                                tuple(data.get("confirmation_options") or ())
                                or ("approve", "reject")
                            ),
                        ),
                        "tool",
                    )
                else:
                    self._set_run_state(f"running {label}...")
            else:
                self._set_run_state(f"running {label}...")
            return
        if message_type == "signal.shell_job.started":
            signature = str(data.get("signature") or "unknown")
            self._active_shell_jobs.add(signature)
            self._refresh_status()
            self._set_shell_job_started(data, signature)
            return
        if message_type == "signal.shell_job.completed":
            signature = str(data.get("signature") or "unknown")
            self._active_shell_jobs.discard(signature)
            self._refresh_status()
            self._write_prefixed_transcript(
                TERMINAL_PREFIX,
                Text(f"Job {signature} is done.", style=SHELL_JOB_STATUS_STYLE),
                prefix_style="bold cyan",
            )
            return
        if message_type == "signal.tool.started":
            label, _ = self._describe_tool(data)
            self._set_run_state(f"running {label}...")
            return
        if message_type == "signal.tool.completed":
            label, _ = self._describe_tool(data)
            tool_name = str(data.get("tool_name") or "")
            if tool_name == "start_subagent":
                return
            if tool_name == "workflow_complete_node":
                return
            if label == "shell":
                self._set_shell_status(data, "Success", style="bold green")
                return
            if tool_name in {"shell_job_status", "shell_job_wait"}:
                result_status = str(data.get("result_status") or "unknown")
                style = (
                    "green"
                    if result_status == "succeeded"
                    else "red"
                    if result_status in {"failed", "cancelled", "lost"}
                    else "cyan"
                )
                self._progress(f"{label}: {result_status}", style=style)
                return
            if tool_name == "workflow_create":
                self._finish_workflow_create(data, succeeded=True)
                return
            return_code = data.get("return_code")
            suffix = f" (exit {return_code})" if return_code is not None else ""
            self._progress(f"{label} finished{suffix}", style="green")
            return
        if message_type == "signal.temp.status":
            total = int(data.get("total_bytes") or 0)
            reclaimable = int(data.get("reclaimable_bytes") or 0)
            reclaimed = int(data.get("reclaimed_bytes") or 0)
            deleted = int(data.get("deleted_artifacts") or 0)
            if reclaimed or deleted:
                self._system(
                    f"temp: deleted {deleted} artifact(s), reclaimed {reclaimed} "
                    f"byte(s); {total} byte(s) remain"
                )
            elif bool(data.get("cleanup_confirmation_required")):
                self._system(
                    f"temp limit reached: {total} byte(s), {reclaimable} safely "
                    "reclaimable; run /temp.cleanup to review deletion"
                )
            return
        if message_type == "signal.tool.failed":
            label, _ = self._describe_tool(data)
            error = str(data.get("error") or "failed")
            if label == "shell":
                self._set_shell_status(data, f"Failed: {error}", style="bold red")
                return
            self._progress(f"{label} failed: {error}", style="red")
            if str(data.get("tool_name") or "") == "workflow_create":
                self._finish_workflow_create(data, succeeded=False)
            return
        if message_type == "signal.subagent.started":
            subagent = str(data.get("subagent_area", "subagent"))
            runtime_id = str(data.get("subagent_runtime_id") or "unknown")
            task_name = str(data.get("task_name") or "").strip()
            self._active_subagents.add(runtime_id)
            self._refresh_status()
            subject = self._describe_subagent(subagent, task_name)
            self._subagent_lines[runtime_id] = (subject, self._progress_indent)
            started_text = f"{subject} is running..."
            self._set_subagent_status(runtime_id, started_text, style="cyan")
            self._progress_indent += 1
            self._set_run_state(started_text)
            return
        if message_type == "signal.subagent.completed":
            subagent = str(data.get("subagent_area", "subagent"))
            runtime_id = str(data.get("subagent_runtime_id") or "unknown")
            self._active_subagents.discard(runtime_id)
            self._refresh_status()
            self._progress_indent = max(0, self._progress_indent - 1)
            subject = self._settled_subagent_subject(runtime_id, subagent)
            self._set_subagent_status(runtime_id, f"{subject} done.", style="green")
            return
        if message_type == "signal.subagent.yielded":
            subagent = str(data.get("subagent_area", "subagent"))
            runtime_id = str(data.get("subagent_runtime_id") or "unknown")
            summary = str(data.get("summary") or "handed control to parent")
            self._active_subagents.discard(runtime_id)
            self._refresh_status()
            self._progress_indent = max(0, self._progress_indent - 1)
            subject = self._settled_subagent_subject(runtime_id, subagent)
            self._set_subagent_status(
                runtime_id, f"{subject} yielded: {summary}", style="#79C0FF"
            )
            return
        if message_type == "signal.subagent.failed":
            subagent = str(data.get("subagent_area", "subagent"))
            runtime_id = str(data.get("subagent_runtime_id") or "unknown")
            self._active_subagents.discard(runtime_id)
            self._refresh_status()
            self._progress_indent = max(0, self._progress_indent - 1)
            subject = self._settled_subagent_subject(runtime_id, subagent)
            self._set_subagent_status(runtime_id, f"{subject} FAILED", style="red")

    def _on_stream_chunk(self, event: PortPackage) -> None:
        """Render one typed tool stdout/stderr chunk in the main history."""

        channel = str(getattr(event.payload, "channel", "stdout"))
        text = str(getattr(event.payload, "content", ""))
        for line in text.splitlines():
            if line:
                self._progress(f"{channel}: {line}", style="dim")

    @staticmethod
    def _task_flow_text(flow: TaskFlowUpdated) -> Text:
        """Format one complete workflow snapshot for the main transcript."""

        status_presentation = {
            "succeeded": ("Done", TASK_FLOW_DONE_STYLE),
            "skipped": ("Done", TASK_FLOW_DONE_STYLE),
            "running": ("Running...", TASK_FLOW_RUNNING_STYLE),
            "awaiting_review": ("Running...", TASK_FLOW_RUNNING_STYLE),
            "pending": ("Pending", TASK_FLOW_PENDING_STYLE),
            "failed": ("Failed", "bold red"),
            "blocked": ("Blocked", "bold red"),
            "interrupted": ("Paused", "bold yellow"),
            "cancelled": ("Cancelled", "dim"),
        }
        text = Text()
        text.append(f"{flow.name} flow:\n", style="bold white")
        for index, node in enumerate(flow.nodes):
            label, style = status_presentation.get(
                node.status, (node.status.title() or "Unknown", "dim")
            )
            text.append(f"  {label:<12}", style=style)
            text.append(node.name, style="white")
            if index < len(flow.nodes) - 1:
                text.append("\n")
        return text

    def _render_task_flow(self, flow: TaskFlowUpdated) -> None:
        """Append or replace one task flow inside the normal transcript."""

        entry_id = f"task-flow:{flow.flow_id}"
        text = self._task_flow_text(flow)
        if not self._replace_transcript(entry_id, text, renderable=text):
            self._write_transcript(text, entry_id=entry_id, pinned=True)

    def _finish_workflow_create(
        self,
        data: dict[str, Any],
        *,
        succeeded: bool,
    ) -> None:
        """Render the created identity and release its buffered task-flow snapshot."""

        signature = str(data.get("signature") or "").strip()
        if signature:
            self._workflow_create_signatures.discard(signature)
        if self._workflow_create_signatures:
            return
        snapshots = tuple(self._pending_task_flows.values())
        self._pending_task_flows.clear()
        if succeeded:
            for snapshot in snapshots:
                self._progress(
                    f"created workflow: {snapshot.name}  {snapshot.flow_id}",
                    style="green",
                )
                self._render_task_flow(snapshot)

    def _runtime_message(self, text: str) -> None:
        """Render runtime control output with the shared aligned transcript writer."""

        self._write_prefixed_transcript(
            "runtime> ",
            text,
            prefix_style="bold magenta",
        )

    def _render_orchestrator_status(self, data: dict[str, Any]) -> None:
        """Render the orchestrator status summary as runtime transcript lines."""

        status = str(data.get("status") or "unknown")
        workspace = str(data.get("workspace") or "")
        self._runtime_message(
            f"orchestrator {status}"
            + (f" (workspace {workspace})" if workspace else " (no workspace)")
        )
        runtimes = data.get("runtimes")
        items = runtimes if isinstance(runtimes, (list, tuple)) else ()
        self._runtime_message(f"{len(items)} runtime(s):")
        for state in items:
            if isinstance(state, dict):
                self._runtime_message(self._format_runtime_state(state))
        modules = data.get("modules")
        for module in modules if isinstance(modules, (list, tuple)) else ():
            if not isinstance(module, dict):
                continue
            message = str(module.get("message") or "")
            self._runtime_message(
                f"module {module.get('module_id') or 'module'} "
                f"{module.get('status') or 'unknown'}"
                + (f": {message}" if message else "")
            )
        scheduler = data.get("scheduler")
        if isinstance(scheduler, dict):
            self._runtime_message(
                f"scheduler {int(scheduler.get('active_runtimes') or 0)} runtime lease(s), "
                f"{int(scheduler.get('active_operations') or 0)} operation lease(s), "
                f"{int(scheduler.get('active_shell_jobs') or 0)} shell job lease(s), "
                f"{int(scheduler.get('waiting_admissions') or 0)} waiting"
            )
        errors = data.get("retention_errors")
        for error in errors if isinstance(errors, (list, tuple)) else ():
            self._runtime_message(f"retention error: {error}")

    @staticmethod
    def _format_runtime_state(state: dict[str, Any]) -> str:
        """Render one serialized runtime state as a compact stable line."""

        runtime_id = str(state.get("runtime_id") or "runtime")
        runtime_kind = str(state.get("runtime_kind") or "unknown")
        status = str(state.get("status") or "unknown")
        operations = int(state.get("active_operations") or 0)
        parent = state.get("parent_runtime_id")
        parent_text = f" parent={parent}" if parent else ""
        return (
            f"{runtime_id} [{runtime_kind}] {status} ops={operations}"
            f"{parent_text}"
        )

    def _apply_session_update(self, data: dict[str, Any]) -> None:
        """Apply backend session metadata to the header and status."""

        title = data.get("title")
        if isinstance(title, str) and title:
            self._session_title = title
        area = data.get("agent_area")
        if isinstance(area, str) and area:
            self._agent_area = area
        self._refresh_header()

        metadata = data.get("session_metadata")
        if isinstance(metadata, dict):
            conversation_status = metadata.get("conversation_status")
            if isinstance(conversation_status, dict):
                self._conv_status = conversation_status
                self._refresh_status()

    def _inspect(self, kind: str, payload: dict[str, Any]) -> None:
        """Log one typed contract item into the event inspector panel."""

        inspector = self.query_one("#inspector", RichLog)
        if kind == "request":
            inspector.write(Text(f"-> {payload.get('type', '?')}", style="yellow"))
        elif kind == "event":
            body = json.dumps(payload.get("data", {}), ensure_ascii=False, default=str)
            inspector.write(Text(f"<- {payload.get('type', '?')}  {body}", style="dim"))

    @staticmethod
    def _describe_run_status(status: str) -> str:
        """Turn a run status value into a status-line phrase."""

        phrases = {
            "running": "working...",
            "waiting": "waiting...",
            "waiting_instruction": "waiting for input...",
            "completed": "ready",
            "interrupted": "interrupted",
            "failed": "run failed",
        }
        return phrases.get(status, status or "working...")

    @staticmethod
    def _describe_tool(data: dict[str, Any]) -> tuple[str, str]:
        """Return a short label and detail string for one tool call."""

        name = str(data.get("tool_name", "tool"))
        if name == "shell_command":
            label = "shell"
        elif name.startswith("shell_job_"):
            label = f'shell job "{name.removeprefix("shell_job_").replace("_", " ")}"'
        else:
            label = name.replace("_", " ")
        arguments = data.get("arguments")
        detail = ""
        if isinstance(arguments, dict):
            if name == "workflow_create":
                title = arguments.get("title")
                detail = title if isinstance(title, str) else ""
            else:
                command = arguments.get("command")
                if isinstance(command, str):
                    detail = command
                else:
                    detail = ", ".join(
                        f"{key}={value}" for key, value in arguments.items()
                    )
        return label, detail

    # --- UI helpers ----------------------------------------------------------

    def _on_connected(
        self,
        _session_id: str,
        _secret_status: dict[str, Any],
        restored: dict[str, Any] | None = None,
    ) -> None:
        """Mark the session ready and enable input."""

        self._connected = True
        if restored is not None:
            self._restore_session(restored)
        self._refresh_header()
        self._set_run_state("ready")
        if self._startup_notice:
            self._system(self._startup_notice)
        composer = self.query_one("#composer", Composer)
        if self._replay is not None:
            composer.placeholder = "Running replay..."
            composer.disabled = True
        else:
            composer.placeholder = "Type a message and press Enter..."
            composer.disabled = False
            composer.focus()

    def _restore_session(self, restored: dict[str, Any]) -> None:
        """Render visible history and restore session-owned presentation metadata."""

        self._clear_transcript()
        self._session_title = str(restored.get("title") or "") or None
        session_config = restored.get("session_config")
        if isinstance(session_config, dict):
            area = session_config.get("agent_area")
            self._agent_area = (
                area if isinstance(area, str) and area else None
            )
        metadata = restored.get("session_metadata")
        if isinstance(metadata, dict):
            conversation_status = metadata.get("conversation_status")
            if isinstance(conversation_status, dict):
                self._conv_status = dict(conversation_status)
        self._progress_indent = 0
        self._active_shell_jobs.clear()
        self._active_subagents.clear()
        self._subagent_lines.clear()
        self._inferring_runtimes.clear()
        self._refresh_thinking()
        for item in self._protocol.replay_session(restored):
            filtered = self._protocol.filter_output_item(item)
            if filtered is not None:
                self._render_output_item(filtered)
        self._progress_indent = 0

    def _begin_run(self) -> None:
        """Reset progress nesting and mark a newly submitted run as active."""

        self._progress_indent = 0
        self._set_run_state("working...")

    def _end_run(self) -> None:
        """Return the status line to idle when no run remains."""

        self._progress_indent = 0
        self._subagent_lines.clear()
        # A run can end without a matching "done" phase - cancelled, failed, or
        # stopped mid-call - so the indicator clears on the run boundary too.
        self._inferring_runtimes.clear()
        self._refresh_thinking()
        self._stop_memory_integration()
        self._set_run_state("ready")

    def _set_run_state(self, text: str) -> None:
        """Update the transient run-state phrase and refresh the status line."""

        self._run_state = text
        self._refresh_status()
        composer = self.query_one("#composer", Composer)
        self._refresh_assistant_hint(composer.text)

    def _refresh_status(self) -> None:
        """Rebuild model/accounting chrome plus live background activity."""

        parts: list[tuple[str, str]] = []
        conv = self._conv_status or {}
        # The frontend selection changes immediately; usage metadata may still
        # describe the previous completed turn until the backend's next update.
        model = (
            REPLAY_MODEL_LABEL
            if self._replay is not None
            else self._client.current_model or conv.get("model")
        )
        if isinstance(model, str) and model:
            parts.append((model, ""))
        activity = self._activity_status_text()
        if activity:
            parts.append((activity, ACTIVITY_STATUS_STYLE))
        total_tokens = conv.get("total_tokens")
        if isinstance(total_tokens, (int, float)):
            parts.append((f"{int(total_tokens)} tok", ""))
        cost = conv.get("total_estimated_cost_usd")
        if isinstance(cost, (int, float)):
            parts.append((f"~${cost:.5f}", ""))
        status = Text()
        for index, (label, style) in enumerate(parts):
            if index:
                status.append(" | ")
            status.append(label, style=style)
        self.query_one("#status", Static).update(status)

    @staticmethod
    def _describe_subagent(area: str, task_name: str) -> str:
        """Name one delegation the way a reader would say it aloud.

        Both halves arrive as identifiers - `internet_research`, `check_the_date`
        - so the underscores come out to leave "Subagent of internet research for
        check the date". Either half can be missing, and the phrase still has to
        read. The result is a subject, not a sentence: the lifecycle handlers
        finish it with "is running..." or "done.".
        """

        readable_area = area.replace("_", " ").strip()
        readable_task = task_name.replace("_", " ").strip()
        subject = f"Subagent of {readable_area}" if readable_area else "Subagent"
        return f"{subject} for {readable_task}" if readable_task else subject

    def _settled_subagent_subject(self, runtime_id: str, area: str) -> str:
        """Return the subject phrase for a delegation that has just settled.

        Only the start signal carries the task name, so the phrase is recalled
        rather than rebuilt. A session restored while a child was already running
        has no memory of it, and falls back to naming the area alone.
        """

        remembered, _ = self._subagent_lines.get(runtime_id, ("", 0))
        return remembered or self._describe_subagent(area, "")

    def _set_subagent_status(
        self,
        runtime_id: str,
        text: str,
        *,
        style: str,
    ) -> None:
        """Create or replace the single visible status line for one subagent.

        The line is written once when the child starts and rewritten in place
        when it settles, so one delegation reads as one entry that changes state
        rather than a pair of lines the reader has to match up. The indent is the
        one in force when the child started, since by the time it finishes the
        nesting has already unwound.
        """

        _, indent = self._subagent_lines.get(runtime_id, ("", self._progress_indent))
        body = Text("  " * indent + text, style=style)
        content = Text.assemble(Text("run> "), body)
        renderable = self._prefixed_renderable("run> ", body, "dim cyan")
        entry_id = f"subagent-status:{runtime_id}"
        if not self._replace_transcript(entry_id, content, renderable=renderable):
            self._write_transcript(content, entry_id=entry_id, renderable=renderable)

    def _activity_status_text(self) -> str:
        """Return pluralized counts for live detached work."""

        parts: list[str] = []
        shell_jobs = len(self._active_shell_jobs)
        if shell_jobs:
            suffix = "" if shell_jobs == 1 else "s"
            parts.append(f"{shell_jobs} shell job{suffix}")
        subagents = len(self._active_subagents)
        if subagents:
            suffix = "" if subagents == 1 else "s"
            parts.append(f"{subagents} subagent{suffix}")
        return ", ".join(parts)

    def _refresh_header(self) -> None:
        """Show session context beside the brand while preserving version chrome."""

        if self._session_title and self._agent_area:
            context = f"{self._session_title} | [{self._agent_area}]"
        elif self._session_title:
            context = self._session_title
        elif self._client.session_id:
            context = f"session {self._client.session_id[:8]}"
        else:
            context = "starting session..."
        self.query_one("#app-context", Static).update(context)

    def _refresh_assistant_hint(self, value: str) -> None:
        """Show command candidates or concise composer help without echoing secrets."""

        if self._protocol.awaiting_model_selection:
            hint = "Enter select  Up history  Esc Esc clear"
        elif value.startswith("/") and not any(character.isspace() for character in value):
            prefix = value[1:].lower()
            candidates = [
                f"/{command.name}"
                for command in self._protocol.list_commands()
                if command.name.startswith(prefix)
            ]
            visible = candidates[:4]
            hint = "  ".join(visible)
            if len(candidates) > len(visible):
                hint = f"{hint}  ..."
            if not hint:
                hint = "No matching commands"
        elif value.startswith("!"):
            hint = "Enter run  Shift+Enter newline  Up history"
        elif value.startswith("/"):
            hint = "Enter run  Shift+Enter newline  Up history"
        elif self._run_state not in {"ready", "connecting"}:
            hint = "Esc stop  Enter send  Shift+Enter newline"
        else:
            hint = "Enter send  Shift+Enter newline  Up history  Esc Esc clear"
        self.query_one("#assistant-hint", Static).update(hint)

    def _progress(
        self,
        text: str,
        style: str = "",
        *,
        entry_id: str | None = None,
        indent: int | None = None,
    ) -> None:
        """Append compact tool/subagent progress to the main history."""

        prefix = "  " * (self._progress_indent if indent is None else indent)
        self._write_prefixed_transcript(
            "run> ",
            Text(prefix + text, style=style),
            prefix_style="dim cyan",
            entry_id=entry_id,
        )

    @staticmethod
    def _tool_status_entry_id(data: dict[str, Any]) -> str | None:
        """Return the stable transcript entry ID for one tool lifecycle."""

        signature = str(data.get("signature") or "").strip()
        return f"tool-status:{signature}" if signature else None

    def _set_shell_status(
        self,
        data: dict[str, Any],
        text: str,
        *,
        style: str,
    ) -> None:
        """Create or replace the single visible status line for a shell call."""

        entry_id = self._tool_status_entry_id(data)
        prefix = " " * len(TERMINAL_PREFIX)
        body = Text(text, style=style)
        content = Text.assemble(prefix, body)
        renderable = self._prefixed_renderable(prefix, body)
        if entry_id is None:
            self._write_transcript(content, renderable=renderable)
            return
        if not self._replace_transcript(entry_id, content, renderable=renderable):
            self._write_transcript(content, entry_id=entry_id, renderable=renderable)

    def _set_shell_job_started(
        self,
        data: dict[str, Any],
        signature: str,
    ) -> None:
        """Replace transient shell progress with the durable job identity."""

        entry_id = self._tool_status_entry_id(data)
        body = Text(f"Started the job {signature}", style=SHELL_JOB_STATUS_STYLE)
        content = Text.assemble(Text(TERMINAL_PREFIX), body)
        renderable = self._prefixed_renderable(
            TERMINAL_PREFIX,
            body,
            "bold cyan",
        )
        if entry_id is None:
            self._write_transcript(content, renderable=renderable)
            return
        if not self._replace_transcript(entry_id, content, renderable=renderable):
            self._write_transcript(content, entry_id=entry_id, renderable=renderable)

    def _clear_interface(self) -> None:
        """Clear all visible logs in response to the shared ``/clear`` directive."""

        self._clear_transcript()
        self.query_one("#inspector", RichLog).clear()

    def _user(self, text: str) -> None:
        """Render one user message."""

        self._write_prefixed_transcript("you> ", text, prefix_style="bold cyan")

    def _assistant(self, text: str) -> None:
        """Render one assistant message."""

        body = Text(text)
        content = Text.assemble(Text("aiix> "), body)
        renderable = self._prefixed_renderable("aiix> ", body, "bold green")
        self._write_transcript(content, renderable=renderable)

    def _refresh_thinking(self) -> None:
        """Show or hide the indicator to match the runtimes currently inferring."""

        if self._inferring_runtimes:
            self._start_thinking()
        else:
            self._stop_thinking()

    def _start_thinking(self) -> None:
        """Pin the pulsing indicator under the transcript."""

        indicator = self.query_one("#thinking", Static)
        if self._thinking_pulse is not None:
            return
        indicator.update(Text(THINKING_TEXT, style=THINKING_STYLE))
        indicator.display = True
        self._thinking_dim = False
        self._thinking_pulse = self.set_interval(
            THINKING_PULSE_SECONDS, self._pulse_thinking
        )
        self._pulse_thinking()

    def _pulse_thinking(self) -> None:
        """Fade the indicator toward the other end of its range."""

        self._thinking_dim = not self._thinking_dim
        self.query_one("#thinking", Static).styles.animate(
            "text_opacity",
            value=THINKING_DIM_OPACITY if self._thinking_dim else 1.0,
            duration=THINKING_PULSE_SECONDS,
        )

    def _stop_thinking(self) -> None:
        """Hide the indicator and leave no animation running behind it."""

        if self._thinking_pulse is not None:
            self._thinking_pulse.stop()
            self._thinking_pulse = None
        indicator = self.query_one("#thinking", Static)
        indicator.styles.text_opacity = 1.0
        indicator.display = False

    def _start_memory_integration(self) -> None:
        """Pin the glowing memory-integration line under the transcript."""

        indicator = self.query_one("#memory-integration", Static)
        indicator.update(Text(MEMORY_INTEGRATING_TEXT, style=MEMORY_INTEGRATING_STYLE))
        indicator.display = True
        if self._memory_pulse is not None:
            return
        self._memory_dim = False
        self._memory_pulse = self.set_interval(
            MEMORY_PULSE_SECONDS, self._pulse_memory_integration
        )
        self._pulse_memory_integration()

    def _pulse_memory_integration(self) -> None:
        """Glow: fade the line toward the other end of its range."""

        self._memory_dim = not self._memory_dim
        self.query_one("#memory-integration", Static).styles.animate(
            "text_opacity",
            value=MEMORY_DIM_OPACITY if self._memory_dim else 1.0,
            duration=MEMORY_PULSE_SECONDS,
        )

    def _stop_memory_integration(self) -> None:
        """Hide the glowing line and leave no animation running behind it."""

        if self._memory_pulse is not None:
            self._memory_pulse.stop()
            self._memory_pulse = None
        indicator = self.query_one("#memory-integration", Static)
        indicator.styles.text_opacity = 1.0
        indicator.display = False

    def _system(self, text: str) -> None:
        """Render one subdued system line."""

        self._write_prefixed_transcript(
            "sys> ",
            Text(text, style="dim"),
            prefix_style="dim",
        )

    def _error(self, text: str) -> None:
        """Render one error line."""

        self._write_prefixed_transcript(
            "error: ",
            Text(text, style="bold red"),
            prefix_style="bold red",
        )

    @staticmethod
    def _prefixed_renderable(prefix: str, body: Text, prefix_style: str = "") -> Table:
        """Build a borderless two-column entry with a hanging body indent."""

        table = Table.grid(padding=0, expand=True)
        table.add_column(width=len(prefix), no_wrap=True)
        table.add_column(ratio=1)
        table.add_row(Text(prefix, style=prefix_style), body)
        return table

    def _write_prefixed_transcript(
        self,
        prefix: str,
        body: str | Text,
        *,
        prefix_style: str = "",
        body_style: str = "",
        entry_id: str | None = None,
    ) -> None:
        """Write an entry whose wrapped lines align after its fixed prefix."""

        body_text = body if isinstance(body, Text) else Text(body, style=body_style)
        plain = Text.assemble(Text(prefix), body_text)
        self._write_transcript(
            plain,
            entry_id=entry_id,
            renderable=self._prefixed_renderable(prefix, body_text, prefix_style),
        )

    def _write_transcript(
        self,
        content: Text,
        *,
        entry_id: str | None = None,
        renderable: Any | None = None,
        pinned: bool = False,
    ) -> None:
        """Write content, keeping pinned status entries after ordinary output."""

        visible = content if renderable is None else renderable
        with self._history_lock:
            pinned_indices = (
                ()
                if pinned
                else tuple(
                    self._transcript_entry_indices[pinned_id]
                    for pinned_id in self._pinned_transcript_entry_ids
                    if pinned_id in self._transcript_entry_indices
                )
            )
            index = min(pinned_indices, default=len(self._history_entries))
            if index == len(self._history_entries):
                self._log().write(visible)
                self._transcript_entries.append(visible)
                self._history_entries.append(content.plain)
            else:
                self._transcript_entries.insert(index, visible)
                self._history_entries.insert(index, content.plain)
                for key, current in tuple(self._transcript_entry_indices.items()):
                    if current >= index:
                        self._transcript_entry_indices[key] = current + 1
                self._rerender_transcript_locked()
            if entry_id is not None:
                self._transcript_entry_indices[entry_id] = index
                if pinned:
                    self._pinned_transcript_entry_ids.add(entry_id)

    def _replace_transcript(
        self,
        entry_id: str,
        content: Text,
        *,
        renderable: Any | None = None,
        final: bool = False,
    ) -> bool:
        """Replace one keyed transcript entry while preserving its position."""

        with self._history_lock:
            index = self._transcript_entry_indices.get(entry_id)
            if index is None:
                return False
            self._transcript_entries[index] = content if renderable is None else renderable
            self._history_entries[index] = content.plain
            if final:
                self._transcript_entry_indices.pop(entry_id, None)
                self._pinned_transcript_entry_ids.discard(entry_id)
            self._rerender_transcript_locked()
            return True

    def _remove_transcript(self, entry_id: str) -> bool:
        """Remove one keyed transient entry and repair following indices."""

        with self._history_lock:
            index = self._transcript_entry_indices.pop(entry_id, None)
            if index is None:
                return False
            self._pinned_transcript_entry_ids.discard(entry_id)
            self._transcript_entries.pop(index)
            self._history_entries.pop(index)
            for key, current in tuple(self._transcript_entry_indices.items()):
                if current > index:
                    self._transcript_entry_indices[key] = current - 1
            self._rerender_transcript_locked()
            return True

    def _rerender_transcript(self) -> None:
        """Reflow every transcript entry for the current terminal width."""

        with self._history_lock:
            self._rerender_transcript_locked()

    def _rerender_transcript_locked(self) -> None:
        """Rebuild visible entries while the history lock is held."""

        log = self._log()
        log.clear()
        for entry in self._transcript_entries:
            log.write(entry)

    def _clear_transcript(self) -> None:
        """Clear both the visible transcript and its plain-text mirror."""

        with self._history_lock:
            self._log().clear()
            self._history_entries.clear()
            self._transcript_entries.clear()
            self._transcript_entry_indices.clear()
            self._pinned_transcript_entry_ids.clear()

    def _conversation_history(self) -> str:
        """Return a thread-safe snapshot of the conversation panel's plain text."""

        with self._history_lock:
            return "\n".join(self._history_entries)

    def _log(self) -> RichLog:
        """Return the transcript widget."""

        return self.query_one("#transcript", RichLog)


def build_parser() -> argparse.ArgumentParser:
    """Build the command-line parser for the TUI."""

    parser = argparse.ArgumentParser(description="aiix terminal UI")
    parser.add_argument(
        "--api_key",
        help="Override the selected model's API key for this session.",
    )
    session_mode = parser.add_mutually_exclusive_group()
    session_mode.add_argument(
        "--load",
        action="store_true",
        help="Choose a saved session to resume, newest first.",
    )
    session_mode.add_argument(
        "--replay",
        type=Path,
        metavar="PATH",
        help="Run a mock replay session automatically from a replay JSON file.",
    )
    parser.add_argument(
        "--load_memory",
        type=Path,
        metavar="PATH",
        help="Use this memory file (or the memory.json in this folder) instead of "
        "the workspace's own memory. It is created on first write.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """Parse arguments and run the TUI."""

    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        app = AiixApp(
            api_key=args.api_key,
            load_session=args.load,
            replay_path=args.replay,
            memory_path=args.load_memory,
        )
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        parser.error(str(exc))
    app.run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
