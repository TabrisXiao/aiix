"""Shell command tool for the aiix prototype."""

from __future__ import annotations

from typing import TYPE_CHECKING, Callable
from uuid import uuid4

from aiix.runtime.runtime_request import TERMINAL_REQUEST_STATUSES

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
    from aiix.runtime.shell_execution import ShellExecutionUnit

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
                "description": "Foreground waits; job returns a durable runtime ID.",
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
            "properties": {"job_id": {"type": "string"}},
            "required": ["job_id"],
        },
        concurrency_class="parallel",
    ),
    ToolDefinition(
        name=SHELL_JOB_WAIT_NAME,
        description="Wait up to 30 seconds for a shell job, then return its status.",
        input_schema={
            "type": "object",
            "properties": {
                "job_id": {"type": "string"},
                "wait_seconds": {"type": "number", "minimum": 0, "maximum": 30},
            },
            "required": ["job_id"],
        },
        concurrency_class="parallel",
    ),
    ToolDefinition(
        name=SHELL_JOB_READ_NAME,
        description="Read a bounded byte range from a shell job stdout or stderr log.",
        input_schema={
            "type": "object",
            "properties": {
                "job_id": {"type": "string"},
                "channel": {"type": "string", "enum": ["stdout", "stderr"]},
                "offset": {"type": "integer", "minimum": 0},
                "limit": {"type": "integer", "minimum": 1, "maximum": 65536},
            },
            "required": ["job_id", "channel"],
        },
        concurrency_class="parallel",
    ),
    ToolDefinition(
        name=SHELL_JOB_CANCEL_NAME,
        description="Request process-tree cancellation for a durable shell job.",
        input_schema={
            "type": "object",
            "properties": {"job_id": {"type": "string"}},
            "required": ["job_id"],
        },
    ),
)


def build_default_tool_registry(
    *,
    include_apply_patch: bool = True,
    shell_execution: "ShellExecutionUnit | None" = None,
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


def _ask_job(
    shell_execution: "ShellExecutionUnit",
    job_id: str,
    *,
    tool_name: str,
    session_id: str,
    payload: dict[str, object],
    context: ToolExecutionContext,
) -> dict[str, object]:
    """Ask one job runtime about itself, through its port.

    A job is a runtime, so asking it something is a request like any other: file the
    signature, send the question to its port, wait for the update that answers it. The
    alternative -- calling into `ShellExecutionUnit` directly -- is the one thing ports
    exist to prevent, and it read a durable manifest on the querying runtime's thread
    to answer for state a different runtime owns.

    **A live job is asked; a departed one is read.** A job runtime is one-shot, so an
    unreachable port means the job finished and its runtime was retired. There is no
    one to ask, and the durable record is the only thing that still holds the outcome
    -- which the requester has already been told once, as the close report in its
    transcript. Routing does not remove that read; it confines it to the case where
    addressing is impossible.

    Also falls back where there is no conduit at all -- a composition with no
    orchestrator, which is a diagnostic build rather than a path production takes.
    """

    conduit = getattr(context, "conduit", None)
    requests = getattr(context, "requests", None)
    action = _JOB_QUERY_ACTIONS[tool_name]
    if conduit is None or requests is None:
        return _read_job_directly(shell_execution, job_id, action, session_id, payload)

    from aiix.orchestration.ports import PORT_ACCEPTED, build_package
    from aiix.runtime.shell_execution import ShellJobModule

    port = conduit.get_port(job_id)
    signature = f"sig_job_query_{uuid4().hex[:12]}"
    requests.plan(signature, {"job_id": job_id, "action": action})
    try:
        requests.mark_dispatched(signature, job_id)
        outcome = port.send(
            build_package(
                ShellJobModule.PortDataType.QUERY,
                signature_id=signature,
                source_runtime_id=context.runtime_id or "",
                session_id=session_id,
                action=action,
                wait_seconds=float(payload.get("wait_seconds", 30.0)),
                channel=str(payload.get("channel", "")),
                offset=int(payload.get("offset", 0)),
                limit=int(payload.get("limit", 32768)),
            )
        )
        if outcome != PORT_ACCEPTED:
            # Nobody to ask. A job runtime is one-shot, so an unreachable one has
            # finished and been retired -- its outcome is in the durable record, and
            # in the requester's transcript as the close report it already sent. That
            # is not a failure to answer; it is the answer arriving from the only
            # place that still holds it.
            requests.cancel(signature)
            return _read_job_directly(
                shell_execution, job_id, action, session_id, payload
            )
        # Bounded, always. `send` returning `accepted` says the package reached the
        # inbox, never that an answer is coming: a job that dies between accepting the
        # query and answering it would otherwise block this tool call forever, and a
        # hung turn is worse than a failed one. A `wait` may legitimately take its full
        # `wait_seconds`, so the bound is that plus room to reply.
        answer = requests.await_response(
            signature,
            timeout=max(60.0, float(payload.get("wait_seconds", 30.0)) + 30.0),
        )
    finally:
        request_state = requests.get(signature)
        if request_state.status not in TERMINAL_REQUEST_STATUSES:
            requests.cancel(signature)
        requests.forget((signature,))
    if not isinstance(answer, dict) or not answer.get("ok", False):
        message = (
            str(answer.get("error"))
            if isinstance(answer, dict) and answer.get("error")
            else "The job did not answer."
        )
        raise RuntimeError(message)
    output = answer.get("output")
    return dict(output) if isinstance(output, dict) else {}


def _read_job_directly(
    shell_execution: "ShellExecutionUnit",
    job_id: str,
    action: str,
    session_id: str,
    payload: dict[str, object],
) -> dict[str, object]:
    """Read a job's state without routing, for a composition that cannot route."""

    if action == "status":
        return shell_execution.agent_status(job_id, session_id=session_id)
    if action == "wait":
        return shell_execution.wait_agent_status(
            job_id,
            session_id=session_id,
            wait_seconds=float(payload.get("wait_seconds", 30.0)),
        )
    if action == "read":
        return shell_execution.read(
            job_id,
            session_id=session_id,
            channel=str(payload.get("channel", "")),
            offset=int(payload.get("offset", 0)),
            limit=int(payload.get("limit", 32768)),
        )
    return shell_execution.cancel(job_id, session_id=session_id)


def _build_job_handler(
    shell_execution: "ShellExecutionUnit",
    tool_name: str,
) -> Callable[[dict[str, object], ToolExecutionContext], ToolResult]:
    """Bind one agent-visible job control tool to the execution unit."""

    def handle(payload: dict[str, object], context: ToolExecutionContext) -> ToolResult:
        job_id = payload.get("job_id")
        if not isinstance(job_id, str) or not job_id:
            return ToolResult(tool_name=tool_name, success=False, error="A job_id is required.")
        session_id = str(context.session_id or "")
        if not session_id:
            return ToolResult(
                tool_name=tool_name,
                success=False,
                error="Shell job control requires a session_id.",
            )
        try:
            output = _ask_job(
                shell_execution,
                job_id,
                tool_name=tool_name,
                session_id=session_id,
                payload=payload,
                context=context,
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
                {"job_id": job_id, "content": str(exc)}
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
