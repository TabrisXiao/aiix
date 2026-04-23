"""Shell command tool for the aiix prototype."""

from __future__ import annotations

import subprocess
import threading
from pathlib import Path

from aiix.runtime.tool_registry import (
    ToolDefinition,
    ToolExecutionContext,
    ToolRegistry,
    ToolResult,
)

SHELL_TOOL_NAME = "shell_command"
SHELL_TOOL_DEFINITION = ToolDefinition(
    name=SHELL_TOOL_NAME,
    description="Execute one local shell command and capture its output.",
    input_schema={
        "type": "object",
        "properties": {
            "command": {"type": "string"},
            "working_directory": {"type": "string"},
        },
        "required": ["command"],
    },
)


def execute_shell_tool(
    payload: dict[str, object],
    context: ToolExecutionContext,
) -> ToolResult:
    """Execute one shell command and return a normalized tool result.

    The shell tool is the only planned local function tool for the first
    prototype. This wrapper keeps the return shape stable for later runtime use.
    The implementation is intentionally narrow and does not try to act as a
    general workflow engine.
    """

    command = payload.get("command")
    if not isinstance(command, str) or not command.strip():
        return ToolResult(
            tool_name=SHELL_TOOL_NAME,
            success=False,
            error="Missing required string field 'command'.",
        )

    working_directory = payload.get("working_directory")
    cwd = Path(working_directory) if isinstance(working_directory, str) else None

    stdout_chunks: list[str] = []
    stderr_chunks: list[str] = []

    try:
        process = subprocess.Popen(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            shell=True,
            cwd=cwd,
            bufsize=1,
        )
    except Exception as exc:  # noqa: BLE001
        return ToolResult(
            tool_name=SHELL_TOOL_NAME,
            success=False,
            error=str(exc),
        )

    def read_stream(channel: str, stream, target_chunks: list[str]) -> None:
        """Read one process stream line by line and forward it to the runtime."""

        if stream is None:
            return

        try:
            for chunk in iter(stream.readline, ""):
                if chunk == "":
                    break
                target_chunks.append(chunk)
                if context.emit_stream is not None:
                    context.emit_stream(channel, chunk)
        finally:
            stream.close()

    stdout_thread = threading.Thread(
        target=read_stream,
        args=("stdout", process.stdout, stdout_chunks),
        daemon=True,
    )
    stderr_thread = threading.Thread(
        target=read_stream,
        args=("stderr", process.stderr, stderr_chunks),
        daemon=True,
    )
    stdout_thread.start()
    stderr_thread.start()

    try:
        return_code = process.wait(timeout=30.0)
    except Exception as exc:  # noqa: BLE001
        process.kill()
        process.wait(timeout=5.0)
        return ToolResult(
            tool_name=SHELL_TOOL_NAME,
            success=False,
            error=str(exc),
        )

    stdout_thread.join(timeout=5.0)
    stderr_thread.join(timeout=5.0)

    return ToolResult(
        tool_name=SHELL_TOOL_NAME,
        success=return_code == 0,
        return_code=return_code,
        output={
            "command": command,
            "working_directory": str(cwd) if cwd is not None else None,
            "stdout": "".join(stdout_chunks),
            "stderr": "".join(stderr_chunks),
        },
    )


def build_default_tool_registry() -> ToolRegistry:
    """Create the default tool registry for the prototype runtime.

    The shell tool is intentionally the only model-callable local function in
    the prototype. Runtime environment facts are injected as session context
    instead of being exposed as a separate callable tool.
    """

    registry = ToolRegistry()
    registry.register(SHELL_TOOL_DEFINITION, execute_shell_tool)
    return registry
