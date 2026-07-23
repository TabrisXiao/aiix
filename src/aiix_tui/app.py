"""aiix TUI — chat with live activity, session info, and a protocol inspector.

Implements docs/tui.md Stages 1–4 (single session throughout):

- Stage 1: send a message, see the reply
- Stage 2: stream live run status, tool activity, and stdout/stderr
- Stage 3: show the backend-assigned session title/category and token/cost status;
  indent delegated subagent activity under its parent
- Stage 4: a toggleable protocol inspector (Ctrl+L) showing raw frames

The transport lives in ``client.py``; this module is the UI. Backend I/O runs in
Textual thread workers so the input box stays responsive.

Stage 5 (interactive tool confirmation / resume) is not built: the backend still
returns NOT_IMPLEMENTED for request.tool.confirm, and its stdio loop processes one
request fully before reading the next, so mid-run stop/confirm cannot be serviced.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from typing import Any

from rich.text import Text
from textual import events, work
from textual.app import App, ComposeResult
from textual.widgets import Footer, Header, Input, RichLog, Static

from .client import BackendClient

# Two ESC presses within this many seconds clear the input box.
DOUBLE_ESCAPE_SECONDS = 0.5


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
    """Read Unicode text from the Windows clipboard via the Win32 API.

    The clipboard is a shared, briefly-locked resource, so ``OpenClipboard`` can
    fail transiently while another process holds it; we retry a few times rather
    than give up (and return a stale value from elsewhere).
    """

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
    """Best-effort read of the operating-system clipboard as text.

    The stock Textual Ctrl+V pastes from Textual's *internal* clipboard, which is
    empty for content copied outside the app. This reaches the real OS clipboard so
    Ctrl+V works with normally-copied text. Returns None when no method succeeds.
    """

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


class Composer(Input):
    """Single-line chat input that keeps the whole pasted payload.

    The stock ``Input`` drops everything after the first newline on paste, so a
    multi-line clipboard (a message, a code snippet) silently loses all but its
    first line. A single-line field cannot show real newlines, so we flatten them
    to spaces — the full content still gets in as one message. Ctrl+V is also
    redirected to the OS clipboard (see ``action_paste``).
    """

    _last_escape_time: float = 0.0

    def on_key(self, event: events.Key) -> None:
        """Clear the input when ESC is pressed twice in quick succession."""

        if event.key != "escape":
            return
        now = time.monotonic()
        if now - self._last_escape_time <= DOUBLE_ESCAPE_SECONDS:
            self.value = ""
            self._last_escape_time = 0.0
        else:
            self._last_escape_time = now
        event.stop()
        event.prevent_default()

    def _insert_pasted_text(self, text: str) -> None:
        """Insert clipboard text at the cursor, flattening newlines to spaces."""

        flattened = " ".join(text.splitlines())
        selection = self.selection
        if selection.is_empty:
            self.insert_text_at_cursor(flattened)
        else:
            self.replace(flattened, *selection)

    def action_paste(self) -> None:
        """Handle Ctrl+V by pasting from the OS clipboard.

        We deliberately do not fall back to Textual's internal clipboard: when the
        OS read fails, inserting stale internal content would paste the *wrong*
        text, which is worse than pasting nothing.
        """

        text = read_os_clipboard()
        if text:
            self._insert_pasted_text(text)

    def _on_paste(self, event: events.Paste) -> None:
        """Insert the entire pasted text with newlines normalized to spaces.

        ``prevent_default`` suppresses the base ``Input._on_paste`` — Textual
        dispatches the handler for every class in the MRO, so without it the stock
        first-line-only insert would run too and duplicate the paste.
        """

        if event.text:
            self._insert_pasted_text(event.text)
        event.prevent_default()
        event.stop()


class AiixApp(App[None]):
    """Chat app: transcript, activity panel, session info, and protocol inspector."""

    TITLE = "aiix"

    CSS = """
    #transcript {
        height: 1fr;
        padding: 0 1;
        background: $surface;
    }
    #activity {
        height: 8;
        padding: 0 1;
        border: round $panel;
        color: $text-muted;
        display: none;
    }
    #inspector {
        height: 12;
        padding: 0 1;
        border: round $accent;
        color: $text-muted;
        display: none;
    }
    #status {
        height: 1;
        padding: 0 1;
        color: $text-muted;
    }
    #composer {
        margin: 0 1 1 1;
    }
    """

    BINDINGS = [
        ("ctrl+q", "quit", "Quit"),
        ("ctrl+l", "toggle_inspector", "Inspector"),
    ]

    def __init__(self, api_key: str | None = None) -> None:
        """Create the app with an optional API key for the backend session."""

        super().__init__()
        self._client = BackendClient(api_key=api_key)
        self._connected = False
        self._run_state = "connecting"
        self._conv_status: dict[str, Any] | None = None
        self._session_title: str | None = None
        self._agent_category: str | None = None
        self._activity_indent = 0

    def compose(self) -> ComposeResult:
        """Lay out the header, transcript, activity, inspector, status, input."""

        yield Header()
        yield RichLog(id="transcript", wrap=True, markup=False)
        yield RichLog(id="activity", wrap=True, markup=False)
        yield RichLog(id="inspector", wrap=True, markup=False)
        yield Static("connecting…", id="status")
        yield Composer(id="composer", placeholder="Connecting to backend…", disabled=True)
        yield Footer()

    def on_mount(self) -> None:
        """Label the panels, wire the inspector observer, and connect."""

        self.query_one("#activity", RichLog).border_title = "activity"
        self.query_one("#inspector", RichLog).border_title = "protocol inspector"
        self._client.set_observer(
            lambda kind, payload: self.call_from_thread(self._inspect, kind, payload)
        )
        self._connect()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        """Handle one submitted line: a slash command or a chat message."""

        if not self._connected:
            return
        content = event.value.strip()
        if not content:
            return
        event.input.value = ""

        # A leading "//" escapes to a literal chat message that starts with "/".
        if content.startswith("//"):
            message = content[1:]
            self._user(message)
            self._send(message)
            return
        if content.startswith("/"):
            self._handle_command(content)
            return

        self._user(content)
        self._send(content)

    def _handle_command(self, line: str) -> None:
        """Dispatch one slash command.

        Kept intentionally small for now — only ``/api`` exists. Later stages
        promote this into a proper command registry (docs/tui.md §7).
        """

        parts = line[1:].split(maxsplit=1)
        name = parts[0].lower() if parts else ""
        argument = parts[1].strip() if len(parts) > 1 else ""

        if name == "api":
            if not argument:
                self._system("usage: /api <api_key>")
                return
            self._set_api_key(argument)
            return

        self._system(f"unknown command: /{name}")

    def action_toggle_inspector(self) -> None:
        """Show or hide the protocol inspector panel."""

        inspector = self.query_one("#inspector", RichLog)
        inspector.display = not inspector.display

    @work(thread=True, group="backend")
    def _connect(self) -> None:
        """Start the backend, create a session, and load any available key."""

        try:
            self._client.start()
        except Exception as exc:  # noqa: BLE001 - surface any startup failure to the UI
            self.call_from_thread(self._error, f"could not start backend: {exc}")
            return
        self.call_from_thread(self._on_connected)

        # Ask the backend to adopt whatever key is already available (e.g. an
        # OPENAI_API_KEY in the environment) and report its status.
        try:
            status = self._client.load_secret_status()
            self.call_from_thread(self._system, self._format_secret_status(status, context="startup"))
        except Exception as exc:  # noqa: BLE001 - a key check failure must not block chat
            self.call_from_thread(self._system, f"could not check API key: {exc}")

    @work(thread=True, group="backend")
    def _set_api_key(self, value: str) -> None:
        """Send a new API key to the backend secret store in a worker thread."""

        self.call_from_thread(self._set_input_enabled, False)
        try:
            status = self._client.set_api_key(value)
            self.call_from_thread(self._system, self._format_secret_status(status, context="set"))
        except Exception as exc:  # noqa: BLE001 - surface secret failures to the UI
            self.call_from_thread(self._error, str(exc))
        finally:
            self.call_from_thread(self._set_input_enabled, True)

    @work(thread=True, group="backend")
    def _send(self, content: str) -> None:
        """Send one message, streaming live activity, and render the reply."""

        self.call_from_thread(self._set_input_enabled, False)
        self.call_from_thread(self._begin_activity)
        try:
            reply = self._client.run_message(
                content,
                on_control=lambda message: self.call_from_thread(self._on_control_event, message),
                on_stream=lambda headers, text: self.call_from_thread(self._on_stream_chunk, headers, text),
            )
            self.call_from_thread(self._assistant, reply)
        except Exception as exc:  # noqa: BLE001 - surface request failures to the UI
            self.call_from_thread(self._error, str(exc))
        finally:
            self.call_from_thread(self._end_activity)
            self.call_from_thread(self._set_input_enabled, True)

    def on_unmount(self) -> None:
        """Tear down the backend process when the app closes."""

        self._client.stop()

    # --- Live event handling (run on the main thread) ----------------------

    def _on_control_event(self, message: dict[str, Any]) -> None:
        """Route one control-plane event to status, header, or activity panel."""

        message_type = str(message.get("type", ""))
        data = message.get("data")
        if not isinstance(data, dict):
            data = {}

        if message_type == "signal.run.status":
            self._set_run_state(self._describe_run_status(str(data.get("status", ""))))
            return
        if message_type == "signal.agent.inference":
            if data.get("phase") == "start":
                self._set_run_state("thinking...")
            return
        if message_type == "signal.session.updated":
            self._apply_session_update(data)
            return
        if message_type == "signal.tool.call_requested":
            label, detail = self._describe_tool(data)
            self._activity(f"> {label}: {detail}".rstrip(), style="cyan")
            self._set_run_state(f"running {label}...")
            return
        if message_type == "signal.tool.completed":
            label, _ = self._describe_tool(data)
            return_code = data.get("return_code")
            suffix = f" (exit {return_code})" if return_code is not None else ""
            self._activity(f"  {label} done{suffix}", style="green")
            return
        if message_type == "signal.tool.failed":
            label, _ = self._describe_tool(data)
            error = str(data.get("error") or "failed")
            self._activity(f"  {label} FAILED: {error}", style="red")
            return
        if message_type == "signal.subagent.started":
            subagent = str(data.get("subagent_type", "subagent"))
            self._activity(f"> delegating to {subagent}...", style="cyan")
            self._activity_indent += 1
            self._set_run_state(f"delegating to {subagent}...")
            return
        if message_type == "signal.subagent.completed":
            subagent = str(data.get("subagent_type", "subagent"))
            self._activity_indent = max(0, self._activity_indent - 1)
            self._activity(f"{subagent} done", style="green")
            return
        if message_type == "signal.subagent.failed":
            subagent = str(data.get("subagent_type", "subagent"))
            self._activity_indent = max(0, self._activity_indent - 1)
            self._activity(f"{subagent} FAILED", style="red")
            return
        # info.run.response, session.status, signal.accepted: not shown as activity.

    def _on_stream_chunk(self, headers: dict[str, str], text: str) -> None:
        """Render one streamed tool stdout/stderr chunk in the activity panel."""

        channel = headers.get("X-Channel", "stdout")
        for line in text.splitlines():
            if line:
                self._activity(f"    {channel}: {line}", style="dim")

    def _apply_session_update(self, data: dict[str, Any]) -> None:
        """Apply a backend session-metadata update to the header and status."""

        title = data.get("title")
        if isinstance(title, str) and title:
            self._session_title = title
        category = data.get("agent_category")
        if isinstance(category, str) and category:
            self._agent_category = category
        self._refresh_header()

        metadata = data.get("session_metadata")
        if isinstance(metadata, dict):
            conversation_status = metadata.get("conversation_status")
            if isinstance(conversation_status, dict):
                self._conv_status = conversation_status
                self._refresh_status()

    def _inspect(self, kind: str, payload: Any) -> None:
        """Log one wire frame into the protocol inspector panel."""

        inspector = self.query_one("#inspector", RichLog)
        if kind == "request":
            inspector.write(Text(f"→ {payload.get('type', '?')}", style="yellow"))
        elif kind == "control":
            body = json.dumps(payload.get("data", {}), ensure_ascii=False)
            inspector.write(Text(f"← {payload.get('type', '?')}  {body}", style="dim"))
        elif kind == "stream":
            headers = payload.get("headers", {})
            channel = headers.get("X-Channel", "stream")
            inspector.write(Text(f"← [stream {channel}] {payload.get('text', '')!r}", style="dim"))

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
        label = "shell" if name == "shell_command" else name.replace("_", " ")
        arguments = data.get("arguments")
        detail = ""
        if isinstance(arguments, dict):
            command = arguments.get("command")
            if isinstance(command, str):
                detail = command
            else:
                detail = ", ".join(f"{key}={value}" for key, value in arguments.items())
        return label, detail

    # --- UI helpers (run on the main thread) -------------------------------

    def _on_connected(self) -> None:
        """Mark the session ready and enable input."""

        self._connected = True
        self._set_run_state("ready")
        self._system(f"session started: {self._client.session_id}")
        composer = self.query_one("#composer", Input)
        composer.placeholder = "Type a message and press Enter…"
        composer.disabled = False
        composer.focus()

    def _begin_activity(self) -> None:
        """Clear and reveal the activity panel at the start of a run."""

        activity = self.query_one("#activity", RichLog)
        activity.clear()
        activity.display = True
        self._activity_indent = 0
        self._set_run_state("working...")

    def _end_activity(self) -> None:
        """Return the status line to idle when a run finishes."""

        self._activity_indent = 0
        self._set_run_state("ready")

    def _set_run_state(self, text: str) -> None:
        """Update the transient run-state phrase and refresh the status line."""

        self._run_state = text
        self._refresh_status()

    def _refresh_status(self) -> None:
        """Rebuild the status line from run state plus session token/cost info."""

        parts: list[str] = []
        conv = self._conv_status or {}
        model = conv.get("model")
        if isinstance(model, str) and model:
            parts.append(model)
        parts.append(self._run_state)
        total_tokens = conv.get("total_tokens")
        if isinstance(total_tokens, (int, float)):
            parts.append(f"{int(total_tokens)} tok")
        cost = conv.get("estimated_cost_usd")
        if isinstance(cost, (int, float)):
            parts.append(f"~${cost:.5f}")
        self.query_one("#status", Static).update(" · ".join(parts))

    def _refresh_header(self) -> None:
        """Show the session title and agent category in the header sub-title."""

        if not self._session_title:
            return
        if self._agent_category:
            self.sub_title = f"{self._session_title} · [{self._agent_category}]"
        else:
            self.sub_title = self._session_title

    def _activity(self, text: str, style: str = "") -> None:
        """Append one line to the activity panel, indented by subagent depth."""

        prefix = "  " * self._activity_indent
        self.query_one("#activity", RichLog).write(Text(prefix + text, style=style))

    def _set_input_enabled(self, enabled: bool) -> None:
        """Enable or disable the composer while a request is in flight."""

        composer = self.query_one("#composer", Input)
        composer.disabled = not enabled
        if enabled:
            composer.focus()

    @staticmethod
    def _format_secret_status(status: dict[str, Any], *, context: str) -> str:
        """Turn a secret status into a user-facing line (never shows the key)."""

        is_set = status.get("is_set")
        masked = status.get("masked") or "set"
        if context == "startup":
            if is_set:
                return f"API key loaded: {masked}"
            return "no API key found — use /api <key> to add one"
        # context == "set"
        if is_set:
            return f"API key stored: {masked}"
        return "API key cleared"

    def _user(self, text: str) -> None:
        """Render one user message."""

        self._log().write(Text.assemble(("you> ", "bold cyan"), text))

    def _assistant(self, text: str) -> None:
        """Render one assistant message."""

        self._log().write(Text.assemble(("aiix> ", "bold green"), text))

    def _system(self, text: str) -> None:
        """Render one subdued system line."""

        self._log().write(Text(f"· {text}", style="dim"))

    def _error(self, text: str) -> None:
        """Render one error line."""

        self._log().write(Text(f"error: {text}", style="bold red"))

    def _log(self) -> RichLog:
        """Return the transcript widget."""

        return self.query_one("#transcript", RichLog)


def build_parser() -> argparse.ArgumentParser:
    """Build the command-line parser for the TUI."""

    parser = argparse.ArgumentParser(description="aiix terminal UI")
    parser.add_argument(
        "--api_key",
        help="OpenAI API key for this session (falls back to the OPENAI_API_KEY env var).",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """Parse arguments and run the TUI."""

    args = build_parser().parse_args(argv)
    api_key = args.api_key or os.environ.get("OPENAI_API_KEY")
    AiixApp(api_key=api_key).run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
