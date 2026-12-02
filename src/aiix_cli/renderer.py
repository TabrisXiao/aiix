"""Terminal presentation for the native CLI frontend.

`CliRenderer` is the presentation half of the CLI: it turns contract `PortPackage`s and
frontend-local `RenderNotice` chrome drained from the frontend's own inbox into
terminal text. It holds no transport, correlation, or run state — the session loop
that drives it lives in `aiix_cli.app`.
"""

from __future__ import annotations

import ctypes
import json
import os
import sys
import threading
from typing import Any, TextIO

from aiix.orchestration.event_contract import SessionCreate, Source, payload_to_dict
from aiix.orchestration.ports import InterfaceEndpoint, PortPackage
from aiix_interface.cost_report import format_cost_report
from aiix_interface.job_recovery import format_job_recovery
from aiix_interface.interaction import confirmation_interaction
from aiix_interface.output_format import format_agent_text

ORANGE = "\x1b[38;5;214m"
GRAY = "\x1b[90m"
# Bold, blinking bright magenta: the closest a plain terminal line gets to a glow.
GLOW = "\x1b[1;5;95m"
GREEN = "\x1b[1;32m"
RESET = "\x1b[0m"
MEMORY_INTEGRATING_TEXT = "learnt some lessons and integrating them into memory..."
MEMORY_DONE_TEXT = "Memory integration done."
ENABLE_VIRTUAL_TERMINAL_PROCESSING = 0x0004
STD_OUTPUT_HANDLE = -11
FALLBACK_LOG_COLOR = 0x000E
FALLBACK_SYSTEM_COLOR = 0x0008
FALLBACK_GLOW_COLOR = 0x000D
FALLBACK_SUCCESS_COLOR = 0x000A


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
        # Requests echoed by `stream_activity`, buffered until their handshake reply
        # arrives to couple onto the same trace line (signature -> request label).
        self._pending_requests: dict[str, str] = {}
        self._output_lock = threading.Lock()
        self._history_lock = threading.RLock()
        self._history_parts: list[str] = []
        self._interactive = False

    def set_interactive(self, interactive: bool) -> None:
        """Enable chat presentation once the startup handshake is complete."""

        self._interactive = interactive

    def record_user_input(self, text: str) -> None:
        """Add one submitted input to the plain diagnostic transcript."""

        self._record_history(f"you> {text}\n")

    def conversation_history(self) -> str:
        """Return a thread-safe plain-text snapshot of rendered CLI history."""

        with self._history_lock:
            return "".join(self._history_parts).rstrip("\n")

    def _record_history(self, text: str) -> None:
        """Append visible unstyled text to the diagnostic transcript."""

        if not text:
            return
        with self._history_lock:
            self._history_parts.append(text)

    # -- IO item rendering ------------------------------------------------------

    def render_item(self, item) -> None:
        """Render one inbox item: a contract `PortPackage` or frontend chrome.

        Contract events drive the formatters directly off `event.data_type` and the
        typed `event.payload.*` fields — there is no dict conversion in the render
        path. `PortPackage.to_dict()` is used only for `--raw`/`--log raw` serialization.
        Everything upstream of the renderer passes typed `PortPackage` objects.
        """

        if isinstance(item, PortPackage):
            if item.data_type is InterfaceEndpoint.PortDataType.STREAM_CHUNK:
                self.on_stream_chunk(item)
            else:
                self.on_control_message(item)
            return

        kind = item.kind
        payload = item.payload
        if kind == "request":
            self.on_request_sent(payload)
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

    def on_request_sent(self, request: PortPackage) -> None:
        """Log one outgoing request (a traced `PortPackage`) when logging is enabled."""

        if self._raw:
            self._write_json(request.to_dict())
            return
        with self._output_lock:
            self._log_protocol_message(request)

    def on_control_message(self, event: PortPackage) -> None:
        """Log, show activity for, and present one incoming control event.

        When `stream_activity` is on, the orchestrator echoes each inbound request
        back to the frontend, so `event` here can be a `request.*` (a trace anchor)
        as well as a `signal.*` / `info.*`.
        """

        if self._raw:
            self._write_json(event.to_dict())
            return
        with self._output_lock:
            self._log_protocol_message(event)
            self._display_control_message(event)
            self._present(event)

    def on_stream_chunk(self, event: PortPackage) -> None:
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
            self._record_history(rendered + "\n")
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
        if response.get("directive") == "interact":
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
                self._record_history(f"error> {text}\n")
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
                self._record_history(stdout if stdout.endswith("\n") else stdout + "\n")
                self._output_stream.write(stdout if stdout.endswith("\n") else stdout + "\n")
            if stderr:
                self._record_history(stderr if stderr.endswith("\n") else stderr + "\n")
                self._output_stream.write(stderr if stderr.endswith("\n") else stderr + "\n")
            self._output_stream.flush()
            self._write_system_message(f"sys> [exit {return_code}]")

    def _present(self, event: PortPackage) -> None:
        """Render the user-facing outcome of a chat turn."""

        if not self._interactive:
            return

        payload = event.payload

        # A refusal is a handshake with `status="busy"`, not a type of its own.
        if (
            event.data_type is InterfaceEndpoint.PortDataType.ACCEPTED
            and getattr(payload, "status", None) == "busy"
        ):
            self._write_system_message(
                "sys> the previous message is still running; wait for it to finish or type /stop."
            )
            return

        if event.data_type is InterfaceEndpoint.PortDataType.ERROR:
            message = getattr(payload, "message", None)
            self._print_assistant_error(message if isinstance(message, str) and message else "Unknown backend error.")
            return

        if event.data_type is InterfaceEndpoint.PortDataType.RUN_RESPONSE:
            content = getattr(payload, "content", None)
            mode = str(getattr(payload, "mode", "final"))
            if mode == "interrupted":
                suffix = f" {content}" if isinstance(content, str) and content.strip() else ""
                self._write_system_message(f"sys> run interrupted.{suffix}")
            elif mode == "compacted":
                self._write_system_message(f"sys> {content}")
            elif mode != "yielded" or (isinstance(content, str) and content.strip()):
                self._print_assistant(content if isinstance(content, str) else "")
            return

        if event.data_type is InterfaceEndpoint.PortDataType.AGENT_MESSAGE:
            content = getattr(payload, "content", None)
            if isinstance(content, str) and content:
                if event.source is Source.SUBAGENT:
                    self._write_system_message(f"subagent> {format_agent_text(content)}")
                else:
                    self._print_assistant(content)
            return

        if (
            event.data_type is InterfaceEndpoint.PortDataType.TOOL_CALL_REQUESTED
            and bool(getattr(payload, "requires_confirmation", False))
        ):
            signature = str(getattr(payload, "signature", ""))
            tool_name = str(getattr(payload, "tool_name", "tool"))
            prompt = (
                "Approve the shell command?"
                if tool_name == "shell_command"
                else f"Approve {tool_name}?"
            )
            interaction = confirmation_interaction(
                signature,
                prompt,
                include_other=True,
                candidates=(
                    tuple(getattr(payload, "confirmation_options", ()))
                    or ("approve", "reject")
                ),
            )
            self._write_system_message(
                "sys> "
                + interaction.prompt
                + "\n"
                + "\n".join(interaction.numbered_lines())
            )

        if event.data_type is InterfaceEndpoint.PortDataType.TOOL_CALL_REQUESTED:
            if str(getattr(payload, "tool_name", "")) == "shell_command":
                arguments = getattr(payload, "arguments", {})
                command = (
                    str(arguments.get("command") or "")
                    if isinstance(arguments, dict)
                    else ""
                )
                if command:
                    self._write_colored_output_line(
                        f"terminal> {command}\n",
                        color_kind="system",
                    )
            return

        if event.data_type is InterfaceEndpoint.PortDataType.SHELL_JOB_STARTED:
            signature = str(getattr(payload, "signature", "unknown"))
            self._write_shell_job_status(f"Started the job {signature}")
            return

        if event.data_type is InterfaceEndpoint.PortDataType.SHELL_JOB_COMPLETED:
            signature = str(getattr(payload, "signature", "unknown"))
            self._write_shell_job_status(f"Job {signature} is done.")
            return

    def _print_assistant(self, text: str) -> None:
        """Print one assistant chat response, offset from the live input line.

        History keeps the model's original text; only the printed line goes
        through the output formatting layer.
        """

        self._record_history(f"aiix> {text}\n")
        self._output_stream.write(f"\naiix> {format_agent_text(text)}\n")
        self._output_stream.flush()

    def _print_assistant_error(self, text: str) -> None:
        """Print one request-scoped error for a chat turn."""

        self._record_history(f"error> {text}\n")
        self._output_stream.write(f"\nerror> {text}\n")
        self._output_stream.flush()

    def _log_protocol_message(self, event: PortPackage) -> None:
        """Print one contract event in the requested logging mode.

        `raw` serializes the event (via `PortPackage.to_dict()`, secrets masked) so a trace
        stays safe in a shared terminal. `format` builds the one-line activity trace
        directly off the typed package — the echoed request anchors the line and each
        later signal extends it.
        """

        if not self._log_mode:
            return

        if self._log_mode == "raw":
            rendered_payload = json.dumps(
                self._mask_sensitive_fields(event), indent=2, ensure_ascii=True
            )
            self._write_colored_log_block(f"\n[{event.source.value}]\n{rendered_payload}\n\n")
        else:
            self._trace_event(event)

    # Events whose payload carries one short, trace-worthy qualifier, shown in
    # parentheses after the step name — e.g. run.status(running), tool.started(shell).
    _TRACE_QUALIFIER_FIELD = {
        InterfaceEndpoint.PortDataType.ERROR: "code",
        InterfaceEndpoint.PortDataType.WORKSPACE_STATUS: "status",
        InterfaceEndpoint.PortDataType.ORCHESTRATOR_STATUS: "status",
        InterfaceEndpoint.PortDataType.SESSION_STATUS: "status",
        InterfaceEndpoint.PortDataType.SESSION_UPDATED: "title",
        InterfaceEndpoint.PortDataType.RUN_STATUS: "status",
        InterfaceEndpoint.PortDataType.AGENT_INFERENCE: "phase",
        InterfaceEndpoint.PortDataType.MEMORY_INTEGRATION: "status",
        InterfaceEndpoint.PortDataType.TOOL_CALL_REQUESTED: "tool_name",
        InterfaceEndpoint.PortDataType.TOOL_STARTED: "tool_name",
        InterfaceEndpoint.PortDataType.TOOL_COMPLETED: "tool_name",
        InterfaceEndpoint.PortDataType.TOOL_FAILED: "tool_name",
        InterfaceEndpoint.PortDataType.SHELL_JOB_STARTED: "signature",
        InterfaceEndpoint.PortDataType.SHELL_JOB_COMPLETED: "signature",
        InterfaceEndpoint.PortDataType.TOOL_EXEC: "tool_name",
        InterfaceEndpoint.PortDataType.SUBAGENT_STARTED: "subagent_area",
        InterfaceEndpoint.PortDataType.SUBAGENT_COMPLETED: "subagent_area",
        InterfaceEndpoint.PortDataType.SUBAGENT_YIELDED: "subagent_area",
        InterfaceEndpoint.PortDataType.SUBAGENT_ITERATION_LIMIT: "subagent_area",
        InterfaceEndpoint.PortDataType.SUBAGENT_FAILED: "subagent_area",
    }

    def _trace_event(self, event: PortPackage) -> None:
        """Render one event as an activity-trace line.

        A request and its handshake reply are coupled onto one line
        (`[trace] run.message --> accepted`); every other signal/info stands on its
        own line (`[trace] session.updated(...)`). Each line is appended once — never
        rewritten in place — so a long turn reads as a short sequence of lines rather
        than one ever-growing (and easily garbled) line.

        An echoed request is buffered until its handshake arrives to couple with it;
        a request that never gets one (e.g. `request.tool.exec`) is flushed onto its
        own line by the next event.
        """

        signature = event.signature
        label = self._trace_label(event)

        if event.data_type.value.startswith("request."):
            if isinstance(signature, str) and signature:
                self._flush_pending_request(signature)
                self._pending_requests[signature] = label
            else:
                self._emit_trace_line(label)
            return

        if (
            event.data_type in self._HANDSHAKE_TYPES
            and isinstance(signature, str)
            and signature in self._pending_requests
        ):
            request_label = self._pending_requests.pop(signature)
            self._emit_trace_line(f"{request_label} --> {label}")
            return

        if isinstance(signature, str) and signature:
            self._flush_pending_request(signature)
        self._emit_trace_line(label)

    _HANDSHAKE_TYPES = frozenset(
        {
            InterfaceEndpoint.PortDataType.ACCEPTED,
            InterfaceEndpoint.PortDataType.ERROR,
        }
    )

    def _flush_pending_request(self, signature: str) -> None:
        """Emit a buffered request that never got its handshake, on its own line."""

        label = self._pending_requests.pop(signature, None)
        if label is not None:
            self._emit_trace_line(label)

    def _emit_trace_line(self, text: str) -> None:
        """Append one `[trace]` line (newline-terminated; never rewritten in place)."""

        self._append_plain_formatted_line(f"[trace] {text}")

    def _trace_label(self, event: PortPackage) -> str:
        """Return the trace segment for one event: its type suffix plus a qualifier.

        The `request.` / `signal.` / `info.` family prefix is dropped (the line
        already implies direction), and a short payload qualifier is appended when
        one is defined — e.g. `run.status(running)`, `tool.started(shell_command)`.
        """

        value = event.data_type.value
        label = value.split(".", 1)[1] if "." in value else value

        field_name = self._TRACE_QUALIFIER_FIELD.get(event.data_type)
        if field_name is not None:
            qualifier = getattr(event.payload, field_name, None)
            if isinstance(qualifier, str) and qualifier:
                return f"{label}({qualifier})"
        return label

    def _append_plain_formatted_line(self, line_text: str) -> None:
        """Append one fallback formatted line when request tracking is unavailable."""

        rendered_line = self._fit_console_line(line_text)
        self._write_colored_log_block(rendered_line + "\n")

    def _mask_sensitive_fields(self, event: PortPackage) -> dict[str, Any]:
        """Return the raw-log serialization of one event with secrets masked.

        `PortPackage.to_dict()` is the raw-log/wire view (kept out of the formatters).
        Only `SESSION_CREATE` carries a `session_config`, which may hold a raw
        `api_key`, so that is the one field masked before printing. The masked
        `session_config` is copied so the event's own payload stays untouched.
        """

        serialized = event.to_dict()
        if not isinstance(event.payload, SessionCreate):
            return serialized

        data = serialized.get("data")
        if not isinstance(data, dict):
            return serialized
        payload = data.get("payload")
        if not isinstance(payload, dict):
            return serialized
        session_config = payload.get("session_config")
        if not isinstance(session_config, dict) or "api_key" not in session_config:
            return serialized

        masked_config = dict(session_config)
        raw_value = masked_config.get("api_key")
        masked_config["api_key"] = (
            self._mask_value(raw_value) if isinstance(raw_value, str) else "***"
        )
        payload["session_config"] = masked_config
        return serialized

    def _mask_value(self, value: str) -> str:
        """Mask a secret value for safe protocol log printing."""

        if len(value) <= 4:
            return "*" * len(value)
        return "*" * (len(value) - 4) + value[-4:]

    def _display_control_message(self, event: PortPackage) -> None:
        """Show important control-plane events in the interactive CLI.

        The CLI stays quiet for most protocol traffic unless logging is enabled,
        but tool lifecycle events are user-visible progress and should be shown
        even in normal chat mode.
        """

        if self._log_mode == "format":
            return

        payload = event.payload

        if event.data_type is InterfaceEndpoint.PortDataType.MEMORY_INTEGRATION:
            status = str(getattr(payload, "status", ""))
            if status == "started":
                self._write_colored_output_line(
                    f"memory> {MEMORY_INTEGRATING_TEXT}\n", color_kind="glow"
                )
            elif status == "completed":
                self._write_colored_output_line(
                    f"memory> {MEMORY_DONE_TEXT}\n", color_kind="success"
                )
            elif status == "timed_out":
                self._write_system_message(
                    "memory> integration is still finishing in the background."
                )
            return

        if event.data_type is InterfaceEndpoint.PortDataType.RUNTIME_CATALOG:
            runtimes = tuple(getattr(payload, "runtimes", ()) or ())
            if not runtimes:
                self._write_system_message("runtime> no runtimes found.")
                return
            self._write_system_message(f"runtime> {len(runtimes)} runtime(s):")
            for state in runtimes:
                self._write_system_message(
                    "runtime> " + self._format_runtime_state(state)
                )
            return

        if event.data_type is InterfaceEndpoint.PortDataType.TEMP_STORAGE_STATUS:
            total = int(getattr(payload, "total_bytes", 0) or 0)
            reclaimable = int(getattr(payload, "reclaimable_bytes", 0) or 0)
            reclaimed = int(getattr(payload, "reclaimed_bytes", 0) or 0)
            deleted = int(getattr(payload, "deleted_artifacts", 0) or 0)
            if reclaimed or deleted:
                self._write_system_message(
                    f"temp> deleted {deleted} artifact(s), reclaimed {reclaimed} byte(s); "
                    f"{total} byte(s) remain."
                )
            elif bool(getattr(payload, "cleanup_confirmation_required", False)):
                self._write_system_message(
                    f"temp> limit reached: {total} byte(s), {reclaimable} safely "
                    "reclaimable. Run /temp.cleanup to review deletion."
                )
            return

        if event.data_type is InterfaceEndpoint.PortDataType.SHELL_JOBS_RECOVERY:
            self._write_system_message(
                "jobs> " + format_job_recovery(payload_to_dict(payload))
            )
            return

        if event.data_type is InterfaceEndpoint.PortDataType.COST_REPORT:
            for line in format_cost_report(payload_to_dict(payload)):
                self._write_system_message(f"cost> {line}")
            return

        if event.data_type is InterfaceEndpoint.PortDataType.ORCHESTRATOR_STATUS:
            for line in self._format_orchestrator_status(payload):
                self._write_system_message(line)
            return

        if event.data_type is InterfaceEndpoint.PortDataType.RUNTIME_STATUS:
            state = getattr(payload, "runtime", None)
            if state is not None:
                self._write_system_message(
                    "runtime> " + self._format_runtime_state(state)
                )
            return

        if event.data_type is InterfaceEndpoint.PortDataType.RUNTIME_CONTROL:
            action = str(getattr(payload, "action", "control"))
            runtime_id = str(getattr(payload, "runtime_id", "runtime"))
            status = str(getattr(payload, "status", "unknown"))
            accepted = bool(getattr(payload, "accepted", True))
            message = str(getattr(payload, "message", "") or "")
            suffix = f" {message}" if message else ""
            outcome = action if accepted else f"{action} rejected"
            self._write_system_message(
                f"runtime> {outcome} {runtime_id}: {status}.{suffix}".rstrip()
            )
            return

        if event.data_type is InterfaceEndpoint.PortDataType.RUNTIME_SUBSCRIPTION:
            runtime_id = getattr(payload, "runtime_id", None) or "all"
            enabled = bool(getattr(payload, "enabled", False))
            action = "watching" if enabled else "stopped watching"
            self._write_system_message(f"runtime> {action} {runtime_id}.")
            return

        if event.data_type is InterfaceEndpoint.PortDataType.RUNTIME_UPDATED:
            state = getattr(payload, "runtime", None)
            if state is not None:
                self._write_system_message(
                    "runtime> updated " + self._format_runtime_state(state)
                )
            return

        if event.data_type is InterfaceEndpoint.PortDataType.TOOL_STARTED:
            raw_tool_name = str(getattr(payload, "tool_name", "tool"))
            if raw_tool_name == "shell_command":
                return
            tool_name = self._format_system_tool_name(raw_tool_name)
            activity = (
                "checking"
                if raw_tool_name == "shell_job_status"
                else "waiting"
                if raw_tool_name == "shell_job_wait"
                else "running"
            )
            self._write_system_message(f"sys> {tool_name} {activity}.")
            return

        if event.data_type is InterfaceEndpoint.PortDataType.TOOL_COMPLETED:
            raw_tool_name = str(getattr(payload, "tool_name", "tool"))
            if raw_tool_name == "shell_command":
                self._write_colored_output_line(
                    "terminal> Success\n",
                    color_kind="system",
                )
                return
            tool_name = self._format_system_tool_name(raw_tool_name)
            result_status = getattr(payload, "result_status", None)
            if raw_tool_name in {"shell_job_status", "shell_job_wait"}:
                self._write_system_message(
                    f"sys> {tool_name}: {result_status or 'unknown'}."
                )
            else:
                self._write_system_message(f"sys> {tool_name} finished.")
            return

        if event.data_type is InterfaceEndpoint.PortDataType.TOOL_FAILED:
            tool_name = self._format_system_tool_name(str(getattr(payload, "tool_name", "tool")))
            error_text = getattr(payload, "error", None)
            if isinstance(error_text, str) and error_text:
                self._write_system_message(f"sys> {tool_name} failed: {error_text}")
            else:
                self._write_system_message(f"sys> {tool_name} failed.")
            return

        if event.data_type is InterfaceEndpoint.PortDataType.SUBAGENT_STARTED:
            subagent_area = str(getattr(payload, "subagent_area", "subagent"))
            self._write_system_message(f"sys> delegating to {subagent_area} subagent...")
            return

        if event.data_type is InterfaceEndpoint.PortDataType.SUBAGENT_COMPLETED:
            subagent_area = str(getattr(payload, "subagent_area", "subagent"))
            self._write_system_message(f"sys> {subagent_area} subagent finished.")
            return

        if event.data_type is InterfaceEndpoint.PortDataType.SUBAGENT_YIELDED:
            subagent_area = str(getattr(payload, "subagent_area", "subagent"))
            summary = str(
                getattr(payload, "summary", "Subagent yielded to its parent.")
            )
            self._write_system_message(
                f"sys> {subagent_area} subagent yielded: {summary}"
            )
            return

        if event.data_type is InterfaceEndpoint.PortDataType.SUBAGENT_ITERATION_LIMIT:
            subagent_area = str(getattr(payload, "subagent_area", "subagent"))
            stuck = " (looked stuck)" if getattr(payload, "looks_stuck", False) else ""
            self._write_system_message(
                f"sys> {subagent_area} subagent stopped at its iteration limit{stuck}; "
                "the main agent takes over."
            )
            return

        if event.data_type is InterfaceEndpoint.PortDataType.SUBAGENT_FAILED:
            subagent_area = str(getattr(payload, "subagent_area", "subagent"))
            error_text = getattr(payload, "error", None)
            if isinstance(error_text, str) and error_text:
                self._write_system_message(f"sys> {subagent_area} subagent failed: {error_text}")
            else:
                self._write_system_message(f"sys> {subagent_area} subagent failed.")
            return

    @classmethod
    def _format_orchestrator_status(cls, payload: object) -> list[str]:
        """Render the orchestrator status summary as stable system lines."""

        status = str(getattr(payload, "status", "unknown"))
        workspace = str(getattr(payload, "workspace", "") or "")
        lines = [
            f"orchestrator> {status}"
            + (f" (workspace {workspace})" if workspace else " (no workspace)")
        ]
        runtimes = tuple(getattr(payload, "runtimes", ()) or ())
        lines.append(f"orchestrator> {len(runtimes)} runtime(s):")
        lines.extend("runtime> " + cls._format_runtime_state(state) for state in runtimes)
        for module in tuple(getattr(payload, "modules", ()) or ()):
            module_id = str(getattr(module, "module_id", "module"))
            module_status = str(getattr(module, "status", "unknown"))
            message = str(getattr(module, "message", "") or "")
            lines.append(
                f"module> {module_id} {module_status}" + (f": {message}" if message else "")
            )
        scheduler = getattr(payload, "scheduler", None)
        if scheduler is not None:
            lines.append(
                "scheduler> "
                f"{int(getattr(scheduler, 'active_runtimes', 0) or 0)} runtime lease(s), "
                f"{int(getattr(scheduler, 'active_operations', 0) or 0)} operation lease(s), "
                f"{int(getattr(scheduler, 'active_shell_jobs', 0) or 0)} shell job lease(s), "
                f"{int(getattr(scheduler, 'waiting_admissions', 0) or 0)} waiting."
            )
        lines.extend(
            f"retention> error: {error}"
            for error in tuple(getattr(payload, "retention_errors", ()) or ())
        )
        return lines

    @staticmethod
    def _format_runtime_state(state: object) -> str:
        """Render one typed runtime state as a compact stable line."""

        runtime_id = str(getattr(state, "runtime_id", "runtime"))
        runtime_kind = str(getattr(state, "runtime_kind", "unknown"))
        status = str(getattr(state, "status", "unknown"))
        operations = int(getattr(state, "active_operations", 0) or 0)
        parent = getattr(state, "parent_runtime_id", None)
        parent_text = f" parent={parent}" if parent else ""
        return (
            f"{runtime_id} [{runtime_kind}] {status} ops={operations}"
            f"{parent_text}"
        )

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

    def _format_system_tool_name(self, tool_name: str) -> str:
        """Return the normal chat-mode label for one tool name."""

        if tool_name == "shell_command":
            return "shell command"
        return tool_name.replace("_", " ")

    def _write_system_message(self, text: str) -> None:
        """Print one subdued system line in the interactive chat view."""

        self._write_colored_output_line(text + "\n", color_kind="system")

    def _write_shell_job_status(self, text: str) -> None:
        """Write a normal terminal prefix followed by orange job-status text."""

        prefix = "terminal> "
        rendered = f"{prefix}{text}\n"
        self._record_history(rendered)

        if self._color_mode == "ansi":
            self._output_stream.write(
                f"{GRAY}{prefix}{ORANGE}{text}\n{RESET}"
            )
            self._output_stream.flush()
            return

        if self._color_mode == "win32":
            prefix_written = self._write_win32_colored_text_with_attribute(
                prefix,
                FALLBACK_SYSTEM_COLOR,
            )
            if prefix_written:
                if not self._write_win32_colored_text_with_attribute(
                    text + "\n",
                    FALLBACK_LOG_COLOR,
                ):
                    self._output_stream.write(text + "\n")
                    self._output_stream.flush()
                return

        self._output_stream.write(rendered)
        self._output_stream.flush()

    def _write_colored_output_line(self, text: str, color_kind: str) -> None:
        """Write one CLI-visible line using the requested presentation color."""

        self._record_history(text)

        if color_kind == "log":
            ansi_color = ORANGE
            fallback_color = FALLBACK_LOG_COLOR
        elif color_kind == "glow":
            ansi_color = GLOW
            fallback_color = FALLBACK_GLOW_COLOR
        elif color_kind == "success":
            ansi_color = GREEN
            fallback_color = FALLBACK_SUCCESS_COLOR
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
