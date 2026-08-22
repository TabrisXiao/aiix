"""The asynchronous tool that starts context-isolated subagent work.

This is the only delegation tool the main agent sees. Its handler runs a subagent in an
isolated context (via `SubagentService`) and returns a compact delegation record,
critical steps, and result, so detailed engineering work never enters the major
conversation.
"""

from __future__ import annotations

from aiix.runtime.runtime_modules import SubagentRuntimeModule
from aiix.runtime.subagent import SubagentService
from aiix.runtime.tool_registry import ToolDefinition, ToolExecutionContext, ToolResult

DELEGATE_TOOL_NAME = "start_subagent"


def build_delegate_tool(
    subagent_service: SubagentService,
) -> tuple[ToolDefinition, object]:
    """Build the delegate tool definition and handler bound to one service.

    The available subagent types and their descriptions are read from the service
    so the model-facing schema stays in sync with the subagent registry.
    """

    profiles = subagent_service.available_types()
    type_names = [profile.subagent_type for profile in profiles]
    type_lines = "\n".join(
        f"- {profile.subagent_type}: {profile.description}" for profile in profiles
    )
    definition = ToolDefinition(
        name=DELEGATE_TOOL_NAME,
        description=(
            "Start codebase investigation or a general coding task in a "
            "specialized subagent. The "
            "subagent. It runs asynchronously in an isolated context. This call "
            "returns its runtime ID and yields; completion later arrives as a new "
            "agent input that resumes inference. "
            "Provide a short task_name that can identify the work in later "
            "context. Available subagent types:\n"
            f"{type_lines}"
        ),
        input_schema={
            "type": "object",
            "properties": {
                "subagent_type": {
                    "type": "string",
                    "enum": type_names,
                    "description": "Which subagent type should handle the task.",
                },
                "task_name": {
                    "type": "string",
                    "description": "Short, specific name for this delegated task.",
                },
                "task": {
                    "type": "string",
                    "description": "Self-contained coding task with the desired outcome and constraints.",
                },
                "context_hints": {
                    "type": "string",
                    "description": "Optional background to focus the subagent.",
                },
            },
            "required": ["subagent_type", "task_name", "task"],
        },
        # Delegation must not hold the shell execution runtime's exclusive lock:
        # the subagent may issue nested shell/apply_patch operations.
        concurrency_class="coordination",
    )

    def handler(payload: dict[str, object], context: ToolExecutionContext) -> ToolResult:
        """Start a subagent and return its context-only acknowledgement."""

        subagent_type = payload.get("subagent_type")
        task_name = payload.get("task_name")
        task = payload.get("task")
        if not isinstance(subagent_type, str) or not subagent_type.strip():
            return ToolResult(
                tool_name=DELEGATE_TOOL_NAME,
                success=False,
                error="Missing required string field 'subagent_type'.",
            )
        if not isinstance(task, str) or not task.strip():
            return ToolResult(
                tool_name=DELEGATE_TOOL_NAME,
                success=False,
                error="Missing required string field 'task'.",
            )
        if not isinstance(task_name, str) or not task_name.strip():
            return ToolResult(
                tool_name=DELEGATE_TOOL_NAME,
                success=False,
                error="Missing required string field 'task_name'.",
            )

        resolved_task_name = task_name.strip()

        # A subagent waits to be released, and the release travels as a package. With
        # no conduit there is no way to send it, so the subagent would wait forever.
        # Refuse at the start rather than deadlock one that has already been created.
        if context.conduit is None:
            return ToolResult(
                tool_name=DELEGATE_TOOL_NAME,
                success=False,
                error=(
                    "Delegation requires a port conduit; this composition cannot "
                    "release a subagent once started."
                ),
            )

        context_hints = payload.get("context_hints")
        if not isinstance(context_hints, str):
            context_hints = None

        result = subagent_service.start(
            conduit=context.conduit,
            subagent_type=subagent_type.strip(),
            task_name=resolved_task_name,
            task=task,
            context_hints=context_hints,
            session_config=context.session_config,
            parent_session_id=context.session_id or "",
            source_runtime_id=context.source_runtime_id or "",
            parent_signature=context.turn_signature or "",
            parent_tool_signature=context.signature,
            frontend_signature=context.frontend_signature,
            origin_command_call_id=context.command_call_id,
            parent_runtime_id=context.source_runtime_id,
        )
        runtime_id = result.runtime_id
        if not result.success:
            return ToolResult(
                tool_name=DELEGATE_TOOL_NAME,
                success=False,
                output={
                    "subagent_type": result.subagent_type,
                    "task_name": resolved_task_name,
                },
                error=result.error or "Could not start subagent.",
            )
        def release() -> None:
            """Tell the subagent the parent has committed, so it may run.

            Sent as a package rather than invoked as a callable the service handed
            back: the two runtimes reach each other through a port, and nothing else.
            Called after the tool result is appended, which is the ordering the
            subagent is waiting for — a result whose cause is not yet in the
            transcript is a result nobody can account for.
            """

            from aiix.orchestration.ports import build_package

            if not runtime_id:
                return
            context.conduit.get_port(runtime_id).send(
                build_package(
                    SubagentRuntimeModule.PortDataType.PROCEED,
                    signature=context.signature,
                )
            )

        return ToolResult(
            tool_name=DELEGATE_TOOL_NAME,
            success=True,
            output={
                "subagent_type": result.subagent_type,
                "task_name": resolved_task_name,
                "runtime_id": runtime_id,
                "status": result.status,
            },
            yield_after_append=True,
            after_append=release,
        )

    return definition, handler
