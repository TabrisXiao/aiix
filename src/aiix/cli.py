"""Interactive CLI client for exercising the aiix backend end to end."""

from __future__ import annotations

import argparse
import ctypes
import json
import os
import sys
import threading
from copy import deepcopy
from dataclasses import dataclass, field
from typing import Any, TextIO

from aiix.bootstrap import build_orchestrator
from aiix.orchestration.event_contract import Event, EventType
from aiix_interface import (
    GatewayClient,
    InterfaceConfig,
    InterfaceError,
    EventBus,
)

ORANGE = "\x1b[38;5;214m"
GRAY = "\x1b[90m"
RESET = "\x1b[0m"
ENABLE_VIRTUAL_TERMINAL_PROCESSING = 0x0004
STD_OUTPUT_HANDLE = -11
FALLBACK_LOG_COLOR = 0x000E
FALLBACK_SYSTEM_COLOR = 0x0008


class COORD(ctypes.Structure):
    """Represent one Win32 console coordinate."""

    _fields_ = [("X", ctypes.c_short), ("Y", ctypes.c_short)]


class SMALL_RECT(ctypes.Structure):
    """Represent one Win32 console rectangle."""

    _fields_ = [
        ("Left", ctypes.c_short),
        ("Top", ctypes.c_short),
        ("Right", ctypes.c_short),
        ("Bottom", ctypes.c_short),
    ]


class CONSOLE_SCREEN_BUFFER_INFO(ctypes.Structure):
    """Hold Win32 console buffer state so colors can be restored safely."""

    _fields_ = [
        ("dwSize", COORD),
        ("dwCursorPosition", COORD),
        ("wAttributes", ctypes.c_ushort),
        ("srWindow", SMALL_RECT),
        ("dwMaximumWindowSize", COORD),
    ]


@dataclass
class FormattedRequestLog:
    """Track one formatted request log line so later events can update it in place."""

    request_id: str
    request_label: str
    steps: list[str] = field(default_factory=list)
    direction_label: str = "ui_to_backend"
    row: int | None = None
    frozen: bool = False


class CliRenderer:
    """Render backend traffic as plain text for the native CLI.

    This is the presentation half of the CLI. It implements the interface
    layer's observer, turning protocol messages and stream chunks into terminal
    output. All transport, correlation, and run state live in
    `aiix_interface.InterfaceProtocol`; this class only draws.

    Its callbacks run on two threads (the layer's reader thread for incoming
    traffic, the main thread for outgoing requests), so writes are serialized by
    an output lock. Chat presentation is gated behind `set_interactive` so the
    startup handshake stays quiet.
    """

    def __init__(
        self,
        log_mode: str | None = None,
        output_stream: TextIO | None = None,
        raw: bool = False,
        simple: bool = False,
    ) -> None:
        """Store presentation preferences and initialize render state.

        In `raw` mode the renderer prints the protocol's structured JSON — each
        `handle_input` result and each backend event/stream frame — indented,
        instead of the human-facing text. It is a direct visual check of the
        wire and the interface contract.

        In `simple` mode it uses plain ANSI output with append-only logs and no
        Win32 console cursor tricks, so it composes with a line editor
        (prompt_toolkit) that owns the terminal.
        """

        self._log_mode = log_mode
        self._raw = raw
        self._simple = simple
        self._output_stream = output_stream or sys.stdout
        self._color_mode = self._detect_color_mode()
        self._formatted_logs: dict[str, FormattedRequestLog] = {}
        self._active_inference_logs: dict[str, FormattedRequestLog] = {}
        self._tool_call_names: dict[str, str] = {}
        self._stream_tool_names: dict[str, str] = {}
        self._output_lock = threading.Lock()
        self._interactive = False

    def set_interactive(self, interactive: bool) -> None:
        """Enable chat presentation once the startup handshake is complete."""

        self._interactive = interactive

    # -- IO item rendering ------------------------------------------------------

    def render_item(self, item) -> None:
        """Render one output-plane item: a contract `Event` or frontend chrome.

        Contract events are converted to their dict view once here — this class is
        pure presentation, and the formatting below is written against that shape.
        Everything upstream of the renderer passes typed `Event` objects.
        """

        if isinstance(item, Event):
            if item.type is EventType.STREAM_CHUNK:
                self.on_stream_chunk(item)
            else:
                self.on_control_message(item.to_dict())
            return

        kind = item.kind
        payload = item.payload
        if kind == "request":
            self.on_request_sent(payload.to_dict() if isinstance(payload, Event) else payload)
        elif kind == "response":
            self.render_response(payload)
        elif kind == "system":
            self._render_system(str(payload or ""))
        elif kind == "closed":
            self.on_backend_closed()

    def _render_system(self, text: str) -> None:
        """Render one frontend chrome line."""

        if not text:
            return
        if self._raw:
            self._write_json({"system": text})
            return
        with self._output_lock:
            self._write_system_message(text)

    # -- Item handlers ----------------------------------------------------------

    def on_request_sent(self, request: dict[str, Any]) -> None:
        """Log one outgoing request when protocol logging is enabled."""

        if self._raw:
            self._write_json(request)
            return
        with self._output_lock:
            self._log_protocol_message("ui_to_backend", request)

    def on_control_message(self, message: dict[str, Any]) -> None:
        """Log, show activity for, and present one incoming control message."""

        if self._raw:
            self._write_json(message)
            return
        with self._output_lock:
            self._log_protocol_message("backend_to_ui", message)
            self._display_control_message(message)
            self._present(message)

    def on_stream_chunk(self, event: Event) -> None:
        """Show one streamed tool stdout/stderr chunk."""

        if self._raw:
            self._write_json(event.to_dict())
            return
        payload = event.payload
        with self._output_lock:
            self._display_stream_frame(
                str(getattr(payload, "channel", "stream")),
                str(getattr(payload, "content", "")),
            )

    def on_backend_closed(self) -> None:
        """Note an unexpected backend disconnect during interactive use."""

        if self._raw:
            self._write_json({"event": "backend_closed"})
            return
        if self._interactive:
            with self._output_lock:
                self._write_system_message("sys> backend connection closed.")

    def _write_json(self, payload: object) -> None:
        """Print one payload as indented JSON for the raw inspection mode."""

        rendered = json.dumps(payload, indent=2, ensure_ascii=True)
        with self._output_lock:
            self._output_stream.write(rendered + "\n")
            self._output_stream.flush()

    def render_response(self, response: dict[str, Any]) -> None:
        """Render one structured `handle_input` result (its `to_dict()` form).

        In raw mode the full response JSON is printed. Otherwise: conversation
        acks render nothing — the assistant reply streams in as backend events —
        while commands and terminal output render their message section;
        directives (quit/clear) are handled by the input loop.
        """

        if self._raw:
            self._write_json(response)
            return

        kind = response.get("kind")
        if kind == "conversation":
            return
        if kind == "terminal_command":
            self._render_terminal_response(response)
            return

        message = response.get("message") or {}
        text = str(message.get("text", ""))
        role = str(message.get("role", "system"))
        if not text:
            return
        with self._output_lock:
            if role == "error":
                self._output_stream.write(f"error> {text}\n")
                self._output_stream.flush()
            else:
                self._write_system_message(text)

    def _render_terminal_response(self, response: dict[str, Any]) -> None:
        """Render a terminal command's captured output and exit status."""

        data = response.get("data") or {}
        stdout = str(data.get("stdout", ""))
        stderr = str(data.get("stderr", ""))
        return_code = data.get("return_code")
        with self._output_lock:
            if stdout:
                self._output_stream.write(stdout if stdout.endswith("\n") else stdout + "\n")
            if stderr:
                self._output_stream.write(stderr if stderr.endswith("\n") else stderr + "\n")
            self._output_stream.flush()
            self._write_system_message(f"sys> [exit {return_code}]")

    def _present(self, message: dict[str, Any]) -> None:
        """Render the user-facing outcome of a chat turn."""

        if not self._interactive:
            return

        message_type = str(message.get("type", ""))
        data = message.get("data")
        if not isinstance(data, dict):
            data = {}

        if message_type == "signal.busy":
            self._write_system_message(
                "sys> the previous message is still running; wait for it to finish or type /stop."
            )
            return

        if message_type == "signal.error":
            self._print_assistant_error(str(data.get("message", "Unknown backend error.")))
            return

        if message_type == "info.run.response":
            content = data.get("content")
            mode = str(data.get("mode", "final"))
            if mode == "interrupted":
                suffix = f" {content}" if isinstance(content, str) and content.strip() else ""
                self._write_system_message(f"sys> run interrupted.{suffix}")
            else:
                self._print_assistant(content if isinstance(content, str) else "")

    def _print_assistant(self, text: str) -> None:
        """Print one assistant chat response, offset from the live input line."""

        self._output_stream.write(f"\naiix> {text}\n")
        self._output_stream.flush()

    def _print_assistant_error(self, text: str) -> None:
        """Print one request-scoped error for a chat turn."""

        self._output_stream.write(f"\nerror> {text}\n")
        self._output_stream.flush()

    def _log_protocol_message(self, direction: str, payload: dict[str, Any]) -> None:
        """Print one protocol payload in the requested logging mode.

        Secrets are masked before printing so protocol logging remains safe to
        use in a shared terminal session or in recorded logs.
        """

        if not self._log_mode:
            return

        safe_payload = self._mask_sensitive_fields(payload)
        if self._log_mode == "raw":
            rendered_payload = json.dumps(safe_payload, indent=2, ensure_ascii=True)
            log_block = f"\n[{direction}]\n{rendered_payload}\n\n"
            self._write_colored_log_block(log_block)
        else:
            self._log_formatted_protocol_message(direction, safe_payload)

    def _log_formatted_protocol_message(self, direction: str, payload: dict[str, Any]) -> None:
        """Render one request-oriented progress line and update it as events arrive.

        The formatted logger is intentionally scaffolded. It only knows a few
        message shapes today, and other protocol types fall back to placeholder
        summaries that can be refined later without changing the request loop.
        """

        request_id = payload.get("request_id")
        if not isinstance(request_id, str) or not request_id:
            fallback_line = f"[{direction}] protocol message received"
            self._append_plain_formatted_line(fallback_line)
            return

        message_type = str(payload.get("type", "unknown"))
        if message_type == "signal.agent.inference":
            self._log_formatted_inference_event(direction, payload)
            return

        if message_type.startswith("signal.tool."):
            self._log_formatted_tool_event(direction, payload)
            return

        if message_type.startswith("signal.subagent."):
            self._log_formatted_subagent_event(direction, payload)
            return

        log_entry = self._formatted_logs.get(request_id)
        if log_entry is None:
            log_entry = self._create_formatted_log_entry(request_id, direction, payload)
            self._formatted_logs[request_id] = log_entry
            self._display_formatted_log_line(log_entry)
            return

        if log_entry.frozen:
            return

        update_step = self._resolve_response_step(message_type, payload)
        if not update_step:
            return

        if update_step not in log_entry.steps:
            log_entry.steps.append(update_step)
            if self._should_freeze_request_log(log_entry, message_type, payload):
                log_entry.frozen = True
            self._display_formatted_log_line(log_entry)

    def _resolve_request_label(self, message_type: str) -> str:
        """Map protocol request types to short formatted-log labels.

        This is a scaffold on purpose. We only need a small amount of request
        naming logic right now, and the mapping can be expanded later as the
        protocol grows.
        """

        request_labels = {
            "request.backend.status_check": "backend.status_check",
        }
        if message_type in request_labels:
            return request_labels[message_type]

        if message_type.startswith("request."):
            return message_type[len("request.") :]
        if message_type.startswith("signal."):
            return message_type[len("signal.") :]
        if message_type.startswith("info."):
            return message_type[len("info.") :]
        return message_type

    def _create_formatted_log_entry(
        self,
        request_id: str,
        direction: str,
        payload: dict[str, Any],
    ) -> FormattedRequestLog:
        """Create the first formatted log entry for one request ID.

        The first message for a request ID becomes the anchor entry, even if the
        request began from the backend side of the transport. This keeps the
        formatted log consistent when messages are observed out of order.
        """

        message_type = str(payload.get("type", "unknown"))
        request_label = self._resolve_payload_request_label(message_type, payload)
        initial_step = self._resolve_initial_log_step(direction, message_type, payload)
        return FormattedRequestLog(
            request_id=request_id,
            request_label=request_label,
            steps=[initial_step],
            direction_label=direction,
        )

    def _resolve_payload_request_label(self, message_type: str, payload: dict[str, Any]) -> str:
        """Resolve a request label for any payload, not only request messages."""

        if message_type.startswith("request."):
            return self._resolve_request_label(message_type)

        data = payload.get("data")
        if isinstance(data, dict):
            request_type = data.get("request_type")
            if isinstance(request_type, str) and request_type:
                return self._resolve_request_label(request_type)

        return self._resolve_request_label(message_type)

    def _resolve_initial_log_step(self, direction: str, message_type: str, payload: dict[str, Any]) -> str:
        """Resolve the first visible progress step for a new formatted log entry."""

        if direction == "ui_to_backend" and message_type.startswith("request."):
            return "sent"

        resolved_step = self._resolve_response_step(message_type, payload)
        if resolved_step:
            return resolved_step
        return "received"

    def _resolve_response_step(self, message_type: str, payload: dict[str, Any]) -> str | None:
        """Return one formatted progress step for a backend response message.

        This is also scaffolded. The current version makes the `status_check`
        example work and gives simple placeholders for other request lifecycles.
        """

        data = payload.get("data")
        if not isinstance(data, dict):
            data = {}

        if message_type == "signal.accepted":
            return "backend accepted"
        if message_type == "signal.error":
            error_message = data.get("message")
            if isinstance(error_message, str) and error_message:
                return f"backend error: {error_message}"
            return "backend error"
        if message_type == "signal.backend.status":
            status = data.get("status")
            if isinstance(status, str) and status:
                return f"backend status: {status}."
            return "backend status updated"
        if message_type == "signal.session.status":
            status = data.get("status")
            if isinstance(status, str) and status:
                return f"session status: {status}"
            return "session event received"
        if message_type == "signal.session.updated":
            title = data.get("title")
            if isinstance(title, str) and title:
                return f"session updated: {title}"
            return "session metadata updated"
        if message_type == "signal.run.status":
            status = data.get("status")
            if isinstance(status, str) and status:
                if status == "running":
                    return "run status: running ..."
                return f"run status: {status}"
            return "run event received"
        if message_type == "info.run.response":
            return "assistant response received"

        # Placeholder fallback for protocol message types we have not shaped yet.
        return f"update: {self._resolve_request_label(message_type)}"

    def _display_formatted_log_line(self, log_entry: FormattedRequestLog) -> None:
        """Write or update one formatted request line in place when possible."""

        line_text = self._build_formatted_log_line(log_entry)
        if log_entry.row is None:
            log_entry.row = self._append_formatted_log_line(line_text)
            return

        if not self._rewrite_formatted_log_line(log_entry.row, line_text):
            log_entry.row = self._append_formatted_log_line(line_text)

    def _build_formatted_log_line(self, log_entry: FormattedRequestLog) -> str:
        """Build the single-line request progress view shown in formatted mode."""

        return f"[{log_entry.direction_label}] {log_entry.request_label}: {' --> '.join(log_entry.steps)}"

    def _append_formatted_log_line(self, line_text: str) -> int | None:
        """Append one formatted log line and return its console row when known."""

        console_row = self._get_console_cursor_row()
        rendered_line = self._fit_console_line(line_text)
        self._write_colored_log_block(rendered_line + "\n")
        return console_row

    def _append_plain_formatted_line(self, line_text: str) -> None:
        """Append one fallback formatted line when request tracking is unavailable."""

        rendered_line = self._fit_console_line(line_text)
        self._write_colored_log_block(rendered_line + "\n")

    def _rewrite_formatted_log_line(self, row: int, line_text: str) -> bool:
        """Rewrite one existing formatted log line in place when the console supports it."""

        if self._simple:
            # Append-only: never move the cursor, so a line editor's rendering
            # (prompt_toolkit) is never disturbed.
            return False
        if os.name == "nt":
            return self._rewrite_win32_console_line(row, line_text)
        return False

    def _mask_sensitive_fields(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Return a copy of one payload with known secret fields masked."""

        safe_payload = deepcopy(payload)
        data = safe_payload.get("data")
        if not isinstance(data, dict):
            return safe_payload

        session_config = data.get("session_config")
        if isinstance(session_config, dict) and "api_key" in session_config:
            raw_value = session_config.get("api_key")
            if isinstance(raw_value, str):
                session_config["api_key"] = self._mask_value(raw_value)
            else:
                session_config["api_key"] = "***"
        return safe_payload

    def _mask_value(self, value: str) -> str:
        """Mask a secret value for safe protocol log printing."""

        if len(value) <= 4:
            return "*" * len(value)
        return "*" * (len(value) - 4) + value[-4:]

    def _display_control_message(self, message: dict[str, Any]) -> None:
        """Show important control-plane events in the interactive CLI.

        The CLI stays quiet for most protocol traffic unless logging is enabled,
        but tool lifecycle events are user-visible progress and should be shown
        even in normal chat mode.
        """

        if self._log_mode == "format":
            return

        message_type = str(message.get("type", ""))
        data = message.get("data")
        if not isinstance(data, dict):
            data = {}

        if message_type == "signal.tool.completed":
            tool_name = self._format_system_tool_name(str(data.get("tool_name", "tool")))
            self._write_system_message(f"sys> ran {tool_name}.")
            return

        if message_type == "signal.tool.failed":
            tool_name = self._format_system_tool_name(str(data.get("tool_name", "tool")))
            error_text = data.get("error")
            if isinstance(error_text, str) and error_text:
                self._write_system_message(f"sys> {tool_name} failed: {error_text}")
            else:
                self._write_system_message(f"sys> {tool_name} failed.")
            return

        if message_type == "signal.subagent.started":
            subagent_type = str(data.get("subagent_type", "subagent"))
            self._write_system_message(f"sys> delegating to {subagent_type} subagent...")
            return

        if message_type == "signal.subagent.completed":
            subagent_type = str(data.get("subagent_type", "subagent"))
            self._write_system_message(f"sys> {subagent_type} subagent finished.")
            return

        if message_type == "signal.subagent.failed":
            subagent_type = str(data.get("subagent_type", "subagent"))
            error_text = data.get("error")
            if isinstance(error_text, str) and error_text:
                self._write_system_message(f"sys> {subagent_type} subagent failed: {error_text}")
            else:
                self._write_system_message(f"sys> {subagent_type} subagent failed.")
            return

    def _display_stream_frame(self, channel: str, content: str) -> None:
        """Show one streamed tool stdout/stderr chunk in the interactive CLI."""

        if self._log_mode != "format":
            return

        prefix = f"{channel}: "
        normalized_content = content.rstrip("\r\n")
        if not normalized_content:
            return

        for line in normalized_content.splitlines():
            self._append_plain_formatted_line(prefix + line)

    def _log_formatted_inference_event(self, direction: str, payload: dict[str, Any]) -> None:
        """Render one inference-start / inference-done log line per agent turn."""

        request_id = payload.get("request_id")
        if not isinstance(request_id, str) or not request_id:
            return

        data = payload.get("data")
        if not isinstance(data, dict):
            data = {}

        phase = data.get("phase")
        if phase == "start":
            log_entry = FormattedRequestLog(
                request_id=request_id,
                request_label="agent inference",
                steps=["start"],
                direction_label=direction,
            )
            self._active_inference_logs[request_id] = log_entry
            self._display_formatted_log_line(log_entry)
            return

        if phase == "done":
            log_entry = self._active_inference_logs.get(request_id)
            if log_entry is None:
                log_entry = FormattedRequestLog(
                    request_id=request_id,
                    request_label="agent inference",
                    steps=["start"],
                    direction_label=direction,
                )
                self._active_inference_logs[request_id] = log_entry
                self._display_formatted_log_line(log_entry)

            if "done" not in log_entry.steps:
                log_entry.steps.append("done")
            self._display_formatted_log_line(log_entry)
            self._active_inference_logs.pop(request_id, None)

    def _log_formatted_subagent_event(self, direction: str, payload: dict[str, Any]) -> None:
        """Render subagent lifecycle brackets as their own formatted lines.

        Inner subagent inference and tool events still render through the normal
        formatted handlers, so this only labels the start and end of the nested
        run. The leading marker visually separates delegated work from the major
        agent's own activity.
        """

        data = payload.get("data")
        if not isinstance(data, dict):
            data = {}

        message_type = str(payload.get("type", ""))
        subagent_type = str(data.get("subagent_type", "subagent"))

        if message_type == "signal.subagent.started":
            self._append_plain_formatted_line(f"[{direction}] subagent {subagent_type}: started")
            return

        if message_type == "signal.subagent.completed":
            confidence = data.get("confidence")
            suffix = f" (confidence {confidence})" if isinstance(confidence, (int, float)) else ""
            self._append_plain_formatted_line(
                f"[{direction}] subagent {subagent_type}: completed{suffix}"
            )
            return

        if message_type == "signal.subagent.failed":
            self._append_plain_formatted_line(f"[{direction}] subagent {subagent_type}: failed")
            return

    def _log_formatted_tool_event(self, direction: str, payload: dict[str, Any]) -> None:
        """Render tool-call lifecycle events as separate function-call blocks."""

        data = payload.get("data")
        if not isinstance(data, dict):
            data = {}

        message_type = str(payload.get("type", ""))
        tool_name = self._format_tool_display_name(str(data.get("tool_name", "tool")))
        tool_call_id = data.get("tool_call_id")
        if isinstance(tool_call_id, str) and tool_call_id:
            self._tool_call_names[tool_call_id] = tool_name

        if message_type == "signal.tool.call_requested":
            self._append_plain_formatted_line(f"[{direction}] agent call function: {tool_name}")
            return

        if message_type == "signal.tool.started":
            stream_id = data.get("stream_id")
            if isinstance(stream_id, str) and stream_id:
                self._stream_tool_names[stream_id] = tool_name
            return

        if message_type == "signal.tool.completed":
            self._append_plain_formatted_line(f"[{direction}] function: {tool_name} done")
            return

        if message_type == "signal.tool.failed":
            self._append_plain_formatted_line(f"[{direction}] function: {tool_name} failed")
            return

    def _should_freeze_request_log(
        self,
        log_entry: FormattedRequestLog,
        message_type: str,
        payload: dict[str, Any],
    ) -> bool:
        """Return whether a request-progress log should stop collecting new steps."""

        if log_entry.request_label == "run.message" and message_type == "signal.run.status":
            data = payload.get("data")
            if isinstance(data, dict) and data.get("status") == "running":
                return True

        return message_type in {"signal.backend.status", "signal.session.status", "signal.error"}

    def _format_tool_display_name(self, tool_name: str) -> str:
        """Return a user-facing label for one tool name."""

        if tool_name == "shell_command":
            return "shell"
        return tool_name.replace("_", " ")

    def _format_system_tool_name(self, tool_name: str) -> str:
        """Return the normal chat-mode label for one tool name."""

        if tool_name == "shell_command":
            return "shell command"
        return tool_name.replace("_", " ")

    def _write_system_message(self, text: str) -> None:
        """Print one subdued system line in the interactive chat view."""

        self._write_colored_output_line(text + "\n", color_kind="system")

    def _write_colored_output_line(self, text: str, color_kind: str) -> None:
        """Write one CLI-visible line using the requested presentation color."""

        if color_kind == "log":
            ansi_color = ORANGE
            fallback_color = FALLBACK_LOG_COLOR
        else:
            ansi_color = GRAY
            fallback_color = FALLBACK_SYSTEM_COLOR

        if self._color_mode == "ansi":
            self._output_stream.write(f"{ansi_color}{text}{RESET}")
            self._output_stream.flush()
            return

        if self._color_mode == "win32":
            if self._write_win32_colored_text_with_attribute(text, fallback_color):
                return

        self._output_stream.write(text)
        self._output_stream.flush()

    def _detect_color_mode(self) -> str:
        """Choose the safest available color output mode for the current console.

        On Windows `cmd.exe`, ANSI colors often need virtual terminal mode to be
        enabled first. If that is unavailable, fall back to a plain Win32 console
        color so logs still stand out.
        """

        if self._simple:
            # A line editor (prompt_toolkit) owns the terminal. Its patch_stdout
            # prints writes as literal text and does NOT interpret embedded ANSI
            # escapes (they would show up as `?[90m` junk), so emit plain text.
            return "plain"

        if not self._stream_supports_color():
            return "plain"

        if os.name != "nt":
            return "ansi"

        if self._enable_windows_virtual_terminal():
            return "ansi"

        if self._can_use_win32_console_colors():
            return "win32"

        return "plain"

    def _stream_supports_color(self) -> bool:
        """Return whether the output stream looks like an interactive terminal."""

        return bool(hasattr(self._output_stream, "isatty") and self._output_stream.isatty())

    def _enable_windows_virtual_terminal(self) -> bool:
        """Enable ANSI escape processing for Windows consoles when available."""

        try:
            handle = ctypes.windll.kernel32.GetStdHandle(STD_OUTPUT_HANDLE)
            if handle in (0, -1):
                return False

            current_mode = ctypes.c_uint()
            if ctypes.windll.kernel32.GetConsoleMode(handle, ctypes.byref(current_mode)) == 0:
                return False

            updated_mode = current_mode.value | ENABLE_VIRTUAL_TERMINAL_PROCESSING
            if ctypes.windll.kernel32.SetConsoleMode(handle, updated_mode) == 0:
                return False
            return True
        except Exception:
            return False

    def _can_use_win32_console_colors(self) -> bool:
        """Return whether Win32 console color APIs are available for fallback use."""

        try:
            handle = ctypes.windll.kernel32.GetStdHandle(STD_OUTPUT_HANDLE)
            if handle in (0, -1):
                return False

            info = CONSOLE_SCREEN_BUFFER_INFO()
            return ctypes.windll.kernel32.GetConsoleScreenBufferInfo(handle, ctypes.byref(info)) != 0
        except Exception:
            return False

    def _write_colored_log_block(self, log_block: str) -> None:
        """Write one log block using the best color strategy available."""

        self._write_colored_output_line(log_block, color_kind="log")

    def _get_console_cursor_row(self) -> int | None:
        """Return the current console row for later in-place formatted log updates."""

        if os.name != "nt":
            return None

        try:
            handle = ctypes.windll.kernel32.GetStdHandle(STD_OUTPUT_HANDLE)
            if handle in (0, -1):
                return None

            info = CONSOLE_SCREEN_BUFFER_INFO()
            if ctypes.windll.kernel32.GetConsoleScreenBufferInfo(handle, ctypes.byref(info)) == 0:
                return None
            return int(info.dwCursorPosition.Y)
        except Exception:
            return None

    def _get_console_width(self) -> int | None:
        """Return the current console width so updated lines can be kept on one row."""

        if os.name != "nt":
            return None

        try:
            handle = ctypes.windll.kernel32.GetStdHandle(STD_OUTPUT_HANDLE)
            if handle in (0, -1):
                return None

            info = CONSOLE_SCREEN_BUFFER_INFO()
            if ctypes.windll.kernel32.GetConsoleScreenBufferInfo(handle, ctypes.byref(info)) == 0:
                return None
            return int(info.srWindow.Right - info.srWindow.Left + 1)
        except Exception:
            return None

    def _fit_console_line(self, line_text: str) -> str:
        """Trim one formatted log line so it stays on a single console row."""

        width = self._get_console_width()
        if width is None or width <= 1:
            return line_text
        if len(line_text) < width:
            return line_text
        if width <= 4:
            return line_text[:width]
        return line_text[: width - 3] + "..."

    def _rewrite_win32_console_line(self, row: int, line_text: str) -> bool:
        """Rewrite one formatted log line at a specific console row on Windows."""

        try:
            handle = ctypes.windll.kernel32.GetStdHandle(STD_OUTPUT_HANDLE)
            if handle in (0, -1):
                return False

            info = CONSOLE_SCREEN_BUFFER_INFO()
            if ctypes.windll.kernel32.GetConsoleScreenBufferInfo(handle, ctypes.byref(info)) == 0:
                return False

            original_position = COORD(info.dwCursorPosition.X, info.dwCursorPosition.Y)
            width = int(info.srWindow.Right - info.srWindow.Left + 1)
            rendered_line = self._fit_console_line(line_text)

            if ctypes.windll.kernel32.SetConsoleCursorPosition(handle, COORD(0, row)) == 0:
                return False

            self._write_colored_line_without_newline(" " * max(width - 1, 1))
            if ctypes.windll.kernel32.SetConsoleCursorPosition(handle, COORD(0, row)) == 0:
                return False

            self._write_colored_line_without_newline(rendered_line)
            if ctypes.windll.kernel32.SetConsoleCursorPosition(handle, original_position) == 0:
                return False
            return True
        except Exception:
            return False

    def _write_colored_line_without_newline(self, line_text: str) -> None:
        """Write one colored log line without moving to the next row."""

        self._write_colored_output_inline(line_text, color_kind="log")

    def _write_win32_colored_block(self, log_block: str) -> bool:
        """Write one log block with Win32 console colors as a Windows fallback."""

        return self._write_win32_colored_text_with_attribute(log_block, FALLBACK_LOG_COLOR)

    def _write_win32_colored_text(self, text: str) -> bool:
        """Write Win32-colored text without adding formatting around the text."""

        return self._write_win32_colored_text_with_attribute(text, FALLBACK_LOG_COLOR)

    def _write_colored_output_inline(self, text: str, color_kind: str) -> None:
        """Write one colored fragment without appending a newline."""

        if color_kind == "log":
            ansi_color = ORANGE
            fallback_color = FALLBACK_LOG_COLOR
        else:
            ansi_color = GRAY
            fallback_color = FALLBACK_SYSTEM_COLOR

        if self._color_mode == "ansi":
            self._output_stream.write(f"{ansi_color}{text}{RESET}")
            self._output_stream.flush()
            return

        if self._color_mode == "win32":
            if self._write_win32_colored_text_with_attribute(text, fallback_color):
                return

        self._output_stream.write(text)
        self._output_stream.flush()

    def _write_win32_colored_text_with_attribute(self, text: str, attribute: int) -> bool:
        """Write Win32-colored text using an explicit console attribute."""

        try:
            handle = ctypes.windll.kernel32.GetStdHandle(STD_OUTPUT_HANDLE)
            if handle in (0, -1):
                return False

            info = CONSOLE_SCREEN_BUFFER_INFO()
            if ctypes.windll.kernel32.GetConsoleScreenBufferInfo(handle, ctypes.byref(info)) == 0:
                return False

            original_attributes = info.wAttributes
            if ctypes.windll.kernel32.SetConsoleTextAttribute(handle, attribute) == 0:
                return False

            self._output_stream.write(text)
            self._output_stream.flush()
            ctypes.windll.kernel32.SetConsoleTextAttribute(handle, original_attributes)
            return True
        except Exception:
            return False


def _render_output_item(client: GatewayClient, renderer: CliRenderer, item) -> None:
    """Update run-completion tracking, then render one output-plane item.

    The client is told about each contract event *before* rendering so
    `has_active_work()` clears exactly when the user sees a turn's terminal event.
    """

    if isinstance(item, Event):
        client.note_output(item)
    renderer.render_item(item)


def _printer_loop(
    client: GatewayClient,
    bus: EventBus,
    renderer: CliRenderer,
    stop_event: threading.Event,
) -> None:
    """Drain the event bus output plane and render each item on one dedicated thread.

    A single consumer is what removes the multi-thread print races: the
    orchestrator's threads and the input path both only *enqueue*; this loop is the
    only printer.
    """

    while not stop_event.is_set():
        item = bus.poll_output(timeout=0.15)
        if item is not None:
            _render_output_item(client, renderer, item)
    for item in bus.drain_output():
        _render_output_item(client, renderer, item)


def run_cli(log_mode: str | None, api_key: str | None, raw: bool = False) -> int:
    """Run the CLI over the in-process orchestration layer.

    The frontend and the orchestrator run in one process and share an in-memory
    `EventBus`. An interactive terminal uses prompt_toolkit so async output can
    print above a persistent input line without clobbering it. A non-interactive
    (piped) stdin, or `--raw`, uses a plain sequential loop.
    """

    config = InterfaceConfig.load(api_key=api_key)
    # `develop_mode` in the config's `cli` section turns on the protocol trace log
    # by default; an explicit `--log` flag still wins.
    effective_log_mode = log_mode
    if effective_log_mode is None and config.develop_mode:
        effective_log_mode = "format"

    # The frontend only seeds `config.json`; the orchestrator creates the rest of
    # the workspace when it handles `request.workspace.init` during startup.
    config.ensure_workspace()
    bus = EventBus()
    orchestrator, _ = build_orchestrator(bus=bus)
    client = GatewayClient(config, bus)

    interactive = (not raw) and sys.stdin.isatty() and sys.stdout.isatty()
    if interactive:
        return _run_interactive(client, bus, orchestrator, effective_log_mode)
    return _run_batch(client, bus, orchestrator, effective_log_mode, raw)


def _run_interactive(
    client: GatewayClient,
    bus: EventBus,
    orchestrator,
    log_mode: str | None,
) -> int:
    """Drive the CLI with a prompt_toolkit line editor for a real terminal.

    `patch_stdout()` makes the printer thread's writes appear *above* a persistent
    `>> ` prompt and redraws the prompt (with whatever the user has typed) below —
    so streamed output never clobbers the input line.
    """

    from prompt_toolkit import PromptSession
    from prompt_toolkit.patch_stdout import patch_stdout
    from prompt_toolkit.shortcuts import clear as _pt_clear

    session: PromptSession = PromptSession()
    with patch_stdout():
        # Created inside patch_stdout so it writes through the patched stdout.
        renderer = CliRenderer(log_mode=log_mode, simple=True)

        def read_line() -> str:
            return session.prompt(">> ")

        return _serve(client, bus, orchestrator, renderer, read_line, clear_screen=_pt_clear)


def _run_batch(
    client: GatewayClient,
    bus: EventBus,
    orchestrator,
    log_mode: str | None,
    raw: bool,
) -> int:
    """Drive the CLI sequentially for piped input or `--raw` (no line editor)."""

    renderer = CliRenderer(log_mode=log_mode, raw=raw)

    def read_line() -> str:
        line = sys.stdin.readline()
        if line == "":
            raise EOFError
        return line.rstrip("\n")

    return _serve(client, bus, orchestrator, renderer, read_line, clear_screen=None)


def _serve(
    client: GatewayClient,
    bus: EventBus,
    orchestrator,
    renderer: CliRenderer,
    read_line,
    clear_screen,
) -> int:
    """Run the session loop: start the orchestrator, handshake, then read + process.

    The orchestrator dispatch loop runs on its own thread reading the shared bus.
    The startup handshake (status + create session) drains the output plane
    directly, so it happens **before** the printer thread starts; the printer then
    becomes the single consumer for the interactive phase. `read_line` raises
    EOFError at end / Ctrl+D and KeyboardInterrupt on Ctrl+C.
    """

    loop_thread = threading.Thread(
        target=orchestrator.run_forever,
        name="aiix-orchestrator",
        daemon=True,
    )
    loop_thread.start()

    stop_event = threading.Event()
    printer: threading.Thread | None = None
    try:
        # Establish the workspace first: the orchestrator has no services until it
        # succeeds, and stops outright if it fails.
        client.init_workspace()
        client.check_status()
        session_id = client.create_session()
        if not renderer._raw:
            bus.emit_system(f"aiix session started: {session_id}")
            _report_api_key_status(client, bus)
            bus.emit_system(
                "Type a message and press Enter. /help for commands, !<cmd> for shell, /q to quit."
            )
        renderer.set_interactive(True)

        # Start the single output consumer only after the blocking handshake, so
        # the two never both drain the output plane.
        printer = threading.Thread(
            target=_printer_loop,
            args=(client, bus, renderer, stop_event),
            name="aiix-cli-printer",
            daemon=True,
        )
        printer.start()

        while True:
            try:
                line = read_line()
            except EOFError:
                break
            except KeyboardInterrupt:
                # Ctrl+C interrupts an active run instead of quitting; press it
                # again (or use /q) when nothing is running to leave.
                if client.has_active_work():
                    client.interrupt_run()
                    continue
                break

            if not line.strip():
                continue

            # Classify + act; the result is pushed to the output plane (rendered by
            # the printer). Only the directive is handled here.
            response = client.handle_input(line)
            if response.directive == "quit":
                break
            if response.directive == "clear" and clear_screen is not None:
                clear_screen()

        # Let any run started right before exit finish streaming its reply so a
        # piped "message then /q" still captures the full turn.
        client.drain()
        return 0
    finally:
        stop_event.set()
        if printer is not None:
            printer.join(timeout=2)
        # Stop the orchestrator loop, then flush whatever it emitted on the way out.
        bus.close_input()
        loop_thread.join(timeout=5)
        for item in bus.drain_output():
            _render_output_item(client, renderer, item)


def _report_api_key_status(client: GatewayClient, bus: EventBus) -> None:
    """Tell the user whether a key was auto-loaded or still needs to be set."""

    status = client.refresh_secret_status()
    store = client.secret_store_label
    if status.get("is_set"):
        bus.emit_system("sys> api key loaded successfully.")
    elif client.secret_store_is_persistent:
        bus.emit_system(f"sys> no api key set. Use /api <key> to save one to {store}.")
    else:
        bus.emit_system("sys> no api key set. Use /api <key> for this session (not persisted here).")


def build_parser() -> argparse.ArgumentParser:
    """Build the CLI argument parser."""

    parser = argparse.ArgumentParser(description="Interactive aiix CLI client")
    parser.add_argument(
        "--log",
        nargs="?",
        const="format",
        choices=("raw", "format"),
        help="Print protocol messages in orange. Use 'raw' or 'format'; 'format' is the default when the flag is present.",
    )
    parser.add_argument(
        "--api_key",
        help="Override the OpenAI API key for this session.",
    )
    parser.add_argument(
        "--raw",
        action="store_true",
        help="Print the protocol's structured JSON (handle_input results and backend "
        "events) as indented JSON instead of rendered text — a direct visual check.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """Parse arguments and run the interactive CLI."""

    parser = build_parser()
    args = parser.parse_args(argv)
    return run_cli(log_mode=args.log, api_key=args.api_key, raw=args.raw)


if __name__ == "__main__":
    raise SystemExit(main())
