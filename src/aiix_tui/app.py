"""aiix TUI wrapper over the shared interface protocol and typed port packages.

The widgets in this module own the app shell (header, composer, inline
interactions, status bar) and frontend directives; the output panel is an
interchangeable view from ``aiix_tui.views``, selected by the session's engine. Parsing,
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
from rich.text import Text
from textual import events, work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.css.query import NoMatches
from textual.containers import Container, Horizontal
from textual.geometry import Size
from textual.message import Message
from textual.screen import ModalScreen
from textual.theme import Theme
from textual.widgets import Label, OptionList, RichLog, Static, TextArea
from textual.widgets.option_list import Option

from aiix.bootstrap import build_orchestrator
from aiix.orchestration.ports import PortPackage
from aiix_tui import __version__
from aiix_tui.transcript import SelectableRichLog
from aiix_tui.views import BaseView, InterfaceView, view_class_for_engine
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
from aiix_interface.context_usage import context_status_label

# Two ESC presses within this many seconds clear the input box.
DOUBLE_ESCAPE_SECONDS = 0.5
MAX_COMPOSER_LINES = 4
HIDE_TERMINAL_CURSOR = Control.show_cursor(False).segment.text
ACTIVITY_STATUS_STYLE = "bold #7DD3FC"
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
        """Focus and highlight the newest session once the list is mounted."""

        self.call_after_refresh(self._focus_newest_session)

    def _focus_newest_session(self) -> None:
        """Highlight and focus the first option, tolerating an unmounted list."""

        try:
            options = self.query_one("#session-options", SessionOptionList)
        except NoMatches:
            self.call_after_refresh(self._focus_newest_session)
            return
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
        # The output panel. Every session starts on the base view; the session's
        # engine, once the backend reports it, may swap in a dedicated one.
        self._view: InterfaceView = BaseView(self, id="output")
        self._client = GatewayClient(
            self._config,
            self._bus,
            core_tool_service=self._orchestrator,
        )
        self._protocol = InterfaceProtocol(
            self._client,
            history_provider=self._conversation_history,
            memory_path=Path(memory_path) if memory_path is not None else None,
        )
        self._orchestrator_thread: threading.Thread | None = None
        self._stop_output = threading.Event()
        self._protocol_lock = threading.RLock()
        self._connected = False
        self._run_state = "connecting"
        self._conv_status: dict[str, Any] | None = None
        # The main agent's last provider-reported context size, seen mid-round
        # before the round's conversation status catches up.
        self._live_context: tuple[int, int | None] | None = None
        self._interaction_queue: deque[_PendingTuiInteraction] = deque()
        self._active_interaction: _PendingTuiInteraction | None = None
        self._awaiting_interaction_direction = False
        self._composer_draft = ""
        self._composer_placeholder = ""
        self._composer_was_disabled = False
        self._session_title: str | None = None
        self._agent_area: str | None = None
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
        yield self._view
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
        self.call_after_refresh(self._reflow_view)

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
            self._view.render_user(parsed.content if is_chat else content)
        is_compact = (
            parsed.kind is InputKind.INTERNAL_COMMAND
            and parsed.command_name == "compact"
            and not parsed.argument.strip()
        )
        if is_chat or is_compact:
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
                self._view.render_user(direction)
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
            self.call_from_thread(self._view.render_error, f"could not start backend: {exc}")
            self._bus.close_input()
            return

        # Before anything of the session renders: a restored transcript is
        # replayed into whichever view the session's engine selects.
        self.call_from_thread(self._install_view, self._client.session_engine)
        self.call_from_thread(self._on_connected, session_id, secret_status, restored)
        if self._replay is not None:
            try:
                self._run_automatic_replay()
            except Exception as exc:  # noqa: BLE001 - keep the TUI available for inspection
                self.call_from_thread(self._view.render_error, f"replay failed: {exc}")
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
        self.call_from_thread(self._view.render_system, "replay completed")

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
            self._view.render_user(str(action.get("content") or ""))
            if not self._client.has_active_work():
                self._begin_run()
            return
        tool_name = str(action.get("tool_name") or "tool")
        arguments = action.get("arguments", {})
        self._view.render_user(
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
            self.call_from_thread(self._view.render_error, f"interface command failed: {exc}")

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
            self.call_from_thread(self._view.render_error, f"tool confirmation failed: {exc}")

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
        """Log one item to the inspector and hand it to the active view."""

        if isinstance(item, PortPackage):
            self._inspect("event", item.to_dict())
        elif item.kind == "request" and isinstance(item.payload, PortPackage):
            self._inspect("request", item.payload.to_dict())
            return
        self._view.render_item(item)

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

    # --- ViewHost: what the active view may ask of the app -----------------

    @property
    def client(self) -> GatewayClient:
        """Return the shared gateway client."""

        return self._client

    def apply_session_update(self, data: dict[str, Any]) -> None:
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
                self._live_context = None
                self.refresh_status()

    def apply_context_usage(self, tokens: int, window: int | None) -> None:
        """Show the main agent's latest context size as soon as a call reports it."""

        self._live_context = (tokens, window)
        self.refresh_status()

    def _inspect(self, kind: str, payload: dict[str, Any]) -> None:
        """Log one typed contract item into the event inspector panel."""

        inspector = self.query_one("#inspector", RichLog)
        if kind == "request":
            inspector.write(Text(f"-> {payload.get('type', '?')}", style="yellow"))
        elif kind == "event":
            body = json.dumps(payload.get("data", {}), ensure_ascii=False, default=str)
            inspector.write(Text(f"<- {payload.get('type', '?')}  {body}", style="dim"))

    # --- UI helpers ----------------------------------------------------------

    async def _install_view(self, engine: str) -> None:
        """Swap in the view registered for the session's engine, if it differs.

        The engine is fixed at session creation, so this runs once, before the
        session's first output; the replaced view has shown nothing worth keeping.
        """

        view_class = view_class_for_engine(engine)
        if type(self._view) is view_class:
            return
        previous = self._view
        replacement = view_class(self, id="output")
        await previous.remove()
        await self.mount(replacement, before="#inspector")
        self._view = replacement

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
        self.set_run_state("ready")
        if self._startup_notice:
            self._view.render_system(self._startup_notice)
        # Unfinished jobs from an earlier run: recover or discard, as the user says.
        with self._protocol_lock:
            recovery = self._protocol.job_recovery_prompt()
        if recovery is not None:
            self._handle_directive(recovery)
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

        self._view.reset()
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
        self._live_context = None
        for item in self._protocol.replay_session(restored):
            filtered = self._protocol.filter_output_item(item)
            if filtered is not None:
                self._render_output_item(filtered)
        # Nesting left over from replayed progress must not indent the next run.
        self._view.begin_run()

    def _begin_run(self) -> None:
        """Reset the view's run state and mark a newly submitted run as active."""

        self._view.begin_run()
        self.set_run_state("working...")

    def end_run(self) -> None:
        """Return the view and the status line to idle when no run remains."""

        self._view.end_run()
        self.set_run_state("ready")

    def request_tool_confirmation(
        self,
        data: dict[str, Any],
        *,
        label: str,
        description: str,
    ) -> None:
        """Queue the inline approval picker for one tool call.

        A replay answers its recorded confirmations itself, so the picker opens
        only for a live run or a replay call scripted as ``manual``.
        """

        signature = str(data.get("signature") or "")
        manual_replay_confirmation = (
            self._replay is not None
            and self._replay.requires_manual_confirmation(signature)
        )
        if self._replay is not None and not manual_replay_confirmation:
            self.set_run_state(f"running {label}...")
            return
        self.set_run_state(f"waiting to approve {label}...")
        prompt = (
            "Approve the shell command?"
            if str(data.get("tool_name") or "") == "shell_command"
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

    def set_run_state(self, text: str) -> None:
        """Update the transient run-state phrase and refresh the status line."""

        self._run_state = text
        self.refresh_status()
        composer = self.query_one("#composer", Composer)
        self._refresh_assistant_hint(composer.text)

    def refresh_status(self) -> None:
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
        context = self._live_context or (
            conv.get("context_tokens"),
            conv.get("context_window_tokens"),
        )
        context_label = context_status_label(*context)
        if context_label:
            parts.append((context_label, ""))
        activity = self._view.activity_status_text()
        if activity:
            parts.append((activity, ACTIVITY_STATUS_STYLE))
        total_tokens = conv.get("total_tokens")
        if isinstance(total_tokens, (int, float)):
            parts.append((f"{int(total_tokens)} tok", ""))
        round_cost = conv.get("last_round_estimated_cost_usd")
        if isinstance(round_cost, (int, float)):
            parts.append((f"round ~${round_cost:.5f}", ""))
        cost = conv.get("total_estimated_cost_usd")
        if isinstance(cost, (int, float)):
            parts.append((f"session ~${cost:.5f}", ""))
        status = Text()
        for index, (label, style) in enumerate(parts):
            if index:
                status.append(" | ")
            status.append(label, style=style)
        self.query_one("#status", Static).update(status)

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

    def _clear_interface(self) -> None:
        """Clear all visible logs in response to the shared ``/clear`` directive."""

        self._view.clear()
        self.query_one("#inspector", RichLog).clear()

    def _reflow_view(self) -> None:
        """Reflow the output panel after a terminal resize."""

        self._view.reflow()

    def _conversation_history(self) -> str:
        """Return a thread-safe snapshot of the conversation panel's plain text."""

        return self._view.conversation_history()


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
