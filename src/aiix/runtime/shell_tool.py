"""Shell command tool for the aiix prototype."""

from __future__ import annotations

from typing import TYPE_CHECKING, Callable
from aiix.runtime.apply_patch_tool import (
    APPLY_PATCH_TOOL_DEFINITION,
    execute_apply_patch_tool,
)
from aiix.runtime.tool_registry import (
    ToolDefinition,
    ToolExecutionContext,
    ToolRegistry,
    ToolResult,
)

if TYPE_CHECKING:
    from aiix.runtime.shell_execution import ShellJobManager

SHELL_TOOL_NAME = "shell_command"
SHELL_TOOL_DEFINITION = ToolDefinition(
    name=SHELL_TOOL_NAME,
    description=(
        "Execute one local shell command and capture its output. Standard input is "
        "disabled. On Windows, use cmd.exe syntax; multiline input runs as a .cmd "
        "file. Do not use timeout.exe for delays because it requires console input; "
        "use PowerShell Start-Sleep instead."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "command": {"type": "string"},
            "working_directory": {"type": "string"},
            "mode": {
                "type": "string",
                "enum": ["foreground", "job"],
                "default": "foreground",
                "description": "Foreground waits; job returns its durable signature.",
            },
            "max_runtime_seconds": {
                "type": "number",
                "minimum": 0.001,
                "description": "Optional policy runtime limit; omitted means unlimited.",
            },
        },
        "required": ["command"],
    },
    concurrency_class="parallel",
    argument_defaults={"mode": "foreground"},
    workspace_argument="working_directory",
)

SHELL_JOB_STATUS_NAME = "shell_job_status"
SHELL_JOB_WAIT_NAME = "shell_job_wait"
SHELL_JOB_READ_NAME = "shell_job_read"
SHELL_JOB_CANCEL_NAME = "shell_job_cancel"

SHELL_JOB_DEFINITIONS = (
    ToolDefinition(
        name=SHELL_JOB_STATUS_NAME,
        description="Read the current status and bounded output tail of a shell job.",
        input_schema={
            "type": "object",
            "properties": {"signature": {"type": "string"}},
            "required": ["signature"],
        },
        concurrency_class="parallel",
    ),
    ToolDefinition(
        name=SHELL_JOB_WAIT_NAME,
        description="Wait up to 30 seconds for a shell job, then return its status.",
        input_schema={
            "type": "object",
            "properties": {
                "signature": {"type": "string"},
                "wait_seconds": {"type": "number", "minimum": 0, "maximum": 30},
            },
            "required": ["signature"],
        },
        concurrency_class="parallel",
    ),
    ToolDefinition(
        name=SHELL_JOB_READ_NAME,
        description="Read a bounded byte range from a shell job stdout or stderr log.",
        input_schema={
            "type": "object",
            "properties": {
                "signature": {"type": "string"},
                "channel": {"type": "string", "enum": ["stdout", "stderr"]},
                "offset": {"type": "integer", "minimum": 0},
                "limit": {"type": "integer", "minimum": 1, "maximum": 65536},
            },
            "required": ["signature", "channel"],
        },
        concurrency_class="parallel",
    ),
    ToolDefinition(
        name=SHELL_JOB_CANCEL_NAME,
        description="Request process-tree cancellation for a durable shell job.",
        input_schema={
            "type": "object",
            "properties": {"signature": {"type": "string"}},
            "required": ["signature"],
        },
    ),
)


def build_default_tool_registry(
    *,
    include_apply_patch: bool = True,
    shell_execution: "ShellJobManager | None" = None,
) -> ToolRegistry:
    """Create the default tool registry for the prototype runtime.

    Shell commands cover inspection and execution; structured patches provide a
    dedicated, workspace-scoped file mutation path. Runtime environment facts
    are injected as session context instead of being a callable tool.
    """

    registry = ToolRegistry()
    if include_apply_patch:
        registry.register(APPLY_PATCH_TOOL_DEFINITION, execute_apply_patch_tool)
    if shell_execution is not None:
        registry.register(SHELL_TOOL_DEFINITION, shell_execution.execute_shell)
        for definition in SHELL_JOB_DEFINITIONS:
            registry.register(
                definition,
                _build_job_handler(shell_execution, definition.name),
            )
    return registry


_JOB_QUERY_ACTIONS = {
    SHELL_JOB_STATUS_NAME: "status",
    SHELL_JOB_WAIT_NAME: "wait",
    SHELL_JOB_READ_NAME: "read",
    SHELL_JOB_CANCEL_NAME: "cancel",
}


def _query_job(
    shell_execution: "ShellJobManager",
    signature: str,
    *,
    tool_name: str,
    session_id: str,
    payload: dict[str, object],
) -> dict[str, object]:
    """Query the manager owned by the runtime already executing this tool call."""

    action = _JOB_QUERY_ACTIONS[tool_name]
    if action == "status":
        return shell_execution.agent_status(signature, session_id=session_id)
    if action == "wait":
        return shell_execution.wait_agent_status(
            signature,
            session_id=session_id,
            wait_seconds=float(payload.get("wait_seconds", 30.0)),
        )
    if action == "read":
        return shell_execution.read(
            signature,
            session_id=session_id,
            channel=str(payload.get("channel", "")),
            offset=int(payload.get("offset", 0)),
            limit=int(payload.get("limit", 32768)),
        )
    return shell_execution.cancel(signature, session_id=session_id)


def _build_job_handler(
    shell_execution: "ShellJobManager",
    tool_name: str,
) -> Callable[[dict[str, object], ToolExecutionContext], ToolResult]:
    """Bind one agent-visible job control tool to the execution unit."""

    def handle(payload: dict[str, object], context: ToolExecutionContext) -> ToolResult:
        signature = payload.get("signature")
        if not isinstance(signature, str) or not signature:
            return ToolResult(
                tool_name=tool_name,
                success=False,
                error="A signature is required.",
            )
        session_id = str(context.session_id or "")
        if not session_id:
            return ToolResult(
                tool_name=tool_name,
                success=False,
                error="Shell job control requires a session_id.",
            )
        try:
            output = _query_job(
                shell_execution,
                signature,
                tool_name=tool_name,
                session_id=session_id,
                payload=payload,
            )
            agent_payload = (
                {
                    "tool_name": tool_name,
                    "result": "success",
                    "output": dict(output),
                }
                if tool_name == SHELL_JOB_CANCEL_NAME
                else None
            )
            return ToolResult(
                tool_name=tool_name,
                success=True,
                output=output,
                agent_payload=agent_payload,
            )
        except (TypeError, ValueError, RuntimeError, TimeoutError) as exc:
            output = (
                {"signature": signature, "content": str(exc)}
                if tool_name == SHELL_JOB_CANCEL_NAME
                else {}
            )
            agent_payload = (
                {
                    "tool_name": tool_name,
                    "result": "failed",
                    "output": dict(output),
                }
                if tool_name == SHELL_JOB_CANCEL_NAME
                else None
            )
            return ToolResult(
                tool_name=tool_name,
                success=False,
                output=output,
                error=str(exc),
                agent_payload=agent_payload,
            )

    return handle
