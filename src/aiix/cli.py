"""Interactive CLI client for exercising the aiix backend end to end."""

from __future__ import annotations

import argparse
import ctypes
import json
import os
import subprocess
import sys
from copy import deepcopy
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, TextIO

from aiix.boundary.stdio_transport import (
    JSON_CONTENT_TYPE,
    TEXT_CONTENT_TYPE,
    parse_json_frame,
    parse_text_frame,
    read_frame,
    write_json_frame,
)
from aiix.domain.protocol import new_message_id, utc_now_iso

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


class CLIClientError(RuntimeError):
    """Raised when the CLI cannot complete an end-to-end backend operation."""


@dataclass
class FormattedRequestLog:
    """Track one formatted request log line so later events can update it in place."""

    request_id: str
    request_label: str
    steps: list[str] = field(default_factory=list)
    direction_label: str = "ui_to_backend"
    row: int | None = None
    frozen: bool = False


class BackendProtocolClient:
    """Manage one backend subprocess and its stdio protocol conversation.

    The CLI uses the same stdio protocol as the UI so manual testing exercises
    the real transport boundary instead of bypassing it with direct imports.
    """

    def __init__(
        self,
        python_executable: str,
        repo_root: Path,
        log_mode: str | None = None,
        output_stream: TextIO | None = None,
    ) -> None:
        """Store process-launch settings and optional protocol log preferences."""

        self._python_executable = python_executable
        self._repo_root = repo_root
        self._log_mode = log_mode
        self._output_stream = output_stream or sys.stdout
        self._process: subprocess.Popen[bytes] | None = None
        self._session_id: str | None = None
        self._color_mode = self._detect_color_mode()
        self._formatted_logs: dict[str, FormattedRequestLog] = {}
        self._active_inference_logs: dict[str, FormattedRequestLog] = {}
        self._tool_call_names: dict[str, str] = {}
        self._stream_tool_names: dict[str, str] = {}

    def start(self) -> None:
        """Launch the backend subprocess in stdio mode."""

        env = dict(os.environ)
        env["PYTHONPATH"] = str(self._repo_root / "src")
        self._process = subprocess.Popen(
            [self._python_executable, "-m", "aiix.main", "--mode", "stdio"],
            cwd=self._repo_root,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )

    def stop(self) -> None:
        """Stop the backend subprocess cleanly when possible."""

        if self._process is None:
            return

        if self._session_id:
            try:
                self.send_request(
                    request_type="request.session.stop",
                    data={"session_id": self._session_id},
                    session_id=self._session_id,
                    stop_when=lambda message: message["type"] in {"event.session.status", "signal.error"},
                )
            except Exception:
                # The CLI should still shut down even if the stop request fails.
                pass

        self._process.terminate()
        try:
            self._process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self._process.kill()
            self._process.wait(timeout=5)

    def status_check(self) -> list[dict[str, Any]]:
        """Run one backend status check to verify the process is ready."""

        return self.send_request(
            request_type="request.backend.status_check",
            data={},
            stop_when=lambda message: message["type"] == "event.backend.status",
        )

    def create_session(self, api_key: str | None = None) -> str:
        """Create one backend session and remember its session ID."""

        session_config: dict[str, Any] = {}
        if api_key:
            session_config["api_key"] = api_key

        messages = self.send_request(
            request_type="request.session.create",
            data={
                "title": "CLI Session",
                "session_config": session_config or None,
            },
            stop_when=lambda message: message["type"] in {"event.session.status", "signal.error"},
        )
        accepted = self._find_message(messages, "signal.accepted")
        session_id = accepted.get("session_id")
        if not isinstance(session_id, str) or not session_id:
            raise CLIClientError("Backend did not return a session_id for session creation.")
        self._session_id = session_id
        return session_id

    def send_chat_message(self, content: str) -> str:
        """Send one chat message and return the final assistant text."""

        if not self._session_id:
            raise CLIClientError("No active session exists for the CLI client.")

        messages = self.send_request(
            request_type="request.run.message",
            data={"content": content},
            session_id=self._session_id,
            stop_when=lambda message: message["type"] in {"event.run.response", "signal.error"},
        )
        response_event = self._find_message(messages, "event.run.response")
        final_content = response_event.get("data", {}).get("content")
        if not isinstance(final_content, str):
            raise CLIClientError("Backend did not return a final assistant response.")
        return final_content

    def send_request(
        self,
        request_type: str,
        data: dict[str, Any],
        stop_when,
        session_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """Send one protocol request and collect messages until a stop condition matches."""

        if self._process is None or self._process.stdin is None or self._process.stdout is None:
            raise CLIClientError("Backend process is not running.")

        request = {
            "schema_version": "0.1",
            "type": request_type,
            "id": new_message_id("cli"),
            "timestamp": utc_now_iso(),
            "direction": "ui_to_backend",
            "request_id": new_message_id("req"),
            "data": {key: value for key, value in data.items() if value is not None},
        }
        if session_id:
            request["session_id"] = session_id

        self._log_protocol_message("ui_to_backend", request)
        write_json_frame(self._process.stdin, request)

        messages: list[dict[str, Any]] = []
        while True:
            frame = read_frame(self._process.stdout)
            if frame is None:
                stderr_text = ""
                if self._process.stderr is not None:
                    stderr_text = self._process.stderr.read().decode("utf-8", errors="replace")
                raise CLIClientError(
                    "Backend process exited unexpectedly.\n"
                    f"stderr:\n{stderr_text}"
                )

            if frame.content_type == JSON_CONTENT_TYPE:
                message = parse_json_frame(frame)
                self._log_protocol_message("backend_to_ui", message)
                self._display_control_message(message)
                messages.append(message)

                if message["type"] == "signal.error":
                    error_data = message.get("data", {})
                    raise CLIClientError(str(error_data.get("message", "Unknown backend error.")))

                if stop_when(message):
                    return messages

                continue

            if frame.content_type == TEXT_CONTENT_TYPE:
                self._display_stream_frame(frame.headers, parse_text_frame(frame))
                continue

            raise CLIClientError(f"Unsupported frame content type: {frame.content_type}")

    def _find_message(self, messages: list[dict[str, Any]], message_type: str) -> dict[str, Any]:
        """Return the first message of the requested type or raise a clear error."""

        for message in messages:
            if message["type"] == message_type:
                return message
        raise CLIClientError(f"Did not receive expected protocol message: {message_type}")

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
        if message_type == "event.agent.inference":
            self._log_formatted_inference_event(direction, payload)
            return

        if message_type.startswith("event.tool."):
            self._log_formatted_tool_event(direction, payload)
            return

        if message_type.startswith("event.subagent."):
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
        if message_type.startswith("event."):
            return message_type[len("event.") :]
        if message_type.startswith("signal."):
            return message_type[len("signal.") :]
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
        if message_type == "event.backend.status":
            status = data.get("status")
            if isinstance(status, str) and status:
                return f"backend status: {status}."
            return "backend status updated"
        if message_type == "event.session.status":
            status = data.get("status")
            if isinstance(status, str) and status:
                return f"session status: {status}"
            return "session event received"
        if message_type == "event.session.updated":
            title = data.get("title")
            if isinstance(title, str) and title:
                return f"session updated: {title}"
            return "session metadata updated"
        if message_type == "event.run.status":
            status = data.get("status")
            if isinstance(status, str) and status:
                if status == "running":
                    return "run status: running ..."
                return f"run status: {status}"
            return "run event received"
        if message_type == "event.run.response":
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

        if message_type == "event.tool.completed":
            tool_name = self._format_system_tool_name(str(data.get("tool_name", "tool")))
            self._write_system_message(f"sys> ran {tool_name}.")
            return

        if message_type == "event.tool.failed":
            tool_name = self._format_system_tool_name(str(data.get("tool_name", "tool")))
            error_text = data.get("error")
            if isinstance(error_text, str) and error_text:
                self._write_system_message(f"sys> {tool_name} failed: {error_text}")
            else:
                self._write_system_message(f"sys> {tool_name} failed.")
            return

        if message_type == "event.subagent.started":
            subagent_type = str(data.get("subagent_type", "subagent"))
            self._write_system_message(f"sys> delegating to {subagent_type} subagent...")
            return

        if message_type == "event.subagent.completed":
            subagent_type = str(data.get("subagent_type", "subagent"))
            self._write_system_message(f"sys> {subagent_type} subagent finished.")
            return

        if message_type == "event.subagent.failed":
            subagent_type = str(data.get("subagent_type", "subagent"))
            error_text = data.get("error")
            if isinstance(error_text, str) and error_text:
                self._write_system_message(f"sys> {subagent_type} subagent failed: {error_text}")
            else:
                self._write_system_message(f"sys> {subagent_type} subagent failed.")
            return

    def _display_stream_frame(self, headers: dict[str, str], content: str) -> None:
        """Show one streamed tool stdout/stderr chunk in the interactive CLI."""

        if self._log_mode != "format":
            return

        channel = headers.get("X-Channel", "stream")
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

        if message_type == "event.subagent.started":
            self._append_plain_formatted_line(f"[{direction}] subagent {subagent_type}: started")
            return

        if message_type == "event.subagent.completed":
            confidence = data.get("confidence")
            suffix = f" (confidence {confidence})" if isinstance(confidence, (int, float)) else ""
            self._append_plain_formatted_line(
                f"[{direction}] subagent {subagent_type}: completed{suffix}"
            )
            return

        if message_type == "event.subagent.failed":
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

        if message_type == "event.tool.call_requested":
            self._append_plain_formatted_line(f"[{direction}] agent call function: {tool_name}")
            return

        if message_type == "event.tool.started":
            stream_id = data.get("stream_id")
            if isinstance(stream_id, str) and stream_id:
                self._stream_tool_names[stream_id] = tool_name
            return

        if message_type == "event.tool.completed":
            self._append_plain_formatted_line(f"[{direction}] function: {tool_name} done")
            return

        if message_type == "event.tool.failed":
            self._append_plain_formatted_line(f"[{direction}] function: {tool_name} failed")
            return

    def _should_freeze_request_log(
        self,
        log_entry: FormattedRequestLog,
        message_type: str,
        payload: dict[str, Any],
    ) -> bool:
        """Return whether a request-progress log should stop collecting new steps."""

        if log_entry.request_label == "run.message" and message_type == "event.run.status":
            data = payload.get("data")
            if isinstance(data, dict) and data.get("status") == "running":
                return True

        return message_type in {"event.backend.status", "event.session.status", "signal.error"}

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


def run_cli(log_mode: str | None, api_key: str | None) -> int:
    """Run the interactive CLI loop against the backend subprocess."""

    repo_root = Path(__file__).resolve().parents[2]
    client = BackendProtocolClient(
        python_executable=sys.executable,
        repo_root=repo_root,
        log_mode=log_mode,
    )
    client.start()

    try:
        client.status_check()
        session_id = client.create_session(api_key=api_key)
        print(f"aiix session started: {session_id}")
        print("Type a message and press Enter. Use /exit to quit.")

        while True:
            try:
                user_input = input("you> ").strip()
            except EOFError:
                print()
                break
            except KeyboardInterrupt:
                print()
                break

            if not user_input:
                continue
            if user_input.lower() in {"/exit", "exit", "quit"}:
                break

            try:
                response = client.send_chat_message(user_input)
            except CLIClientError as exc:
                print(f"error> {exc}")
                continue

            print(f"aiix> {response}")

        return 0
    finally:
        client.stop()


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
    return parser


def main(argv: list[str] | None = None) -> int:
    """Parse arguments and run the interactive CLI."""

    parser = build_parser()
    args = parser.parse_args(argv)
    return run_cli(log_mode=args.log, api_key=args.api_key)


if __name__ == "__main__":
    raise SystemExit(main())
