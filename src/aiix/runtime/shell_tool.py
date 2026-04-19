"""Shell command tool for the aiix prototype."""

from __future__ import annotations

import subprocess
from pathlib import Path

from aiix.runtime.tool_registry import ToolDefinition, ToolRegistry, ToolResult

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


def execute_shell_tool(payload: dict[str, object]) -> ToolResult:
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

    try:
        completed = subprocess.run(
            command,
            capture_output=True,
            text=True,
            shell=True,
            check=False,
            cwd=cwd,
            timeout=30.0,
        )
    except Exception as exc:  # noqa: BLE001
        return ToolResult(
            tool_name=SHELL_TOOL_NAME,
            success=False,
            error=str(exc),
        )

    return ToolResult(
        tool_name=SHELL_TOOL_NAME,
        success=completed.returncode == 0,
        return_code=completed.returncode,
        output={
            "command": command,
            "working_directory": str(cwd) if cwd is not None else None,
            "stdout": completed.stdout,
            "stderr": completed.stderr,
        },
    )


def build_default_tool_registry() -> ToolRegistry:
    """Create the default tool registry for the prototype runtime.

    The registry contains only the shell command tool for now because the user
    requested a single local function tool in the first prototype.
    """

    registry = ToolRegistry()
    registry.register(SHELL_TOOL_DEFINITION, execute_shell_tool)
    return registry
