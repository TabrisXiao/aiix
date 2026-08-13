"""The delegate tool that hands coding work to a subagent.

This is the only delegation tool the main agent sees. Its handler runs a subagent in an
isolated context (via `SubagentService`) and returns a compact delegation record,
critical steps, and result, so detailed engineering work never enters the major
conversation.
"""

from __future__ import annotations

from aiix.runtime.subagent import SubagentService
from aiix.runtime.tool_registry import ToolDefinition, ToolExecutionContext, ToolResult

DELEGATE_TOOL_NAME = "call_subagent"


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
            "Delegate codebase investigation or a general coding task to a "
            "specialized subagent. The "
            "subagent works in an isolated context and returns only a compact "
            "delegation record, critical steps, and result, keeping your own "
            "context clean. "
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
        # Delegation must not hold the standby tool's exclusive operation lock:
        # the subagent may issue nested shell/apply_patch operations.
        concurrency_class="coordination",
    )

    def handler(payload: dict[str, object], context: ToolExecutionContext) -> ToolResult:
        """Run a subagent and return its durable delegation context record."""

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

        context_hints = payload.get("context_hints")
        if not isinstance(context_hints, str):
            context_hints = None

        result = subagent_service.run(
            subagent_type=subagent_type.strip(),
            task_name=resolved_task_name,
            task=task,
            context_hints=context_hints,
            session_config=context.session_config,
            event_sink=context.event_sink,
            parent_session_id=context.session_id or "",
            source_runtime_id=context.source_runtime_id or "",
            parent_turn_signature=context.turn_signature or "",
            parent_tool_signature=context.signature,
            cancellation=context.cancellation,
            request_id=context.request_id,
            origin_command_call_id=context.command_call_id,
            parent_runtime_id=context.source_runtime_id,
        )
        runtime_id = result.runtime_id
        delegation_record = (
            f"delegate the {resolved_task_name} to the subagent "
            f"(runtime_id: {runtime_id or 'unavailable'})"
        )
        task_result = result.result if result.success else (result.error or "")
        return ToolResult(
            tool_name=DELEGATE_TOOL_NAME,
            success=result.success,
            output={
                "subagent_type": result.subagent_type,
                "task_name": resolved_task_name,
                "runtime_id": result.runtime_id,
                "delegation_record": delegation_record,
                "critical_steps": result.critical_steps,
                "result": task_result,
                "references": result.references,
                "confidence": result.confidence,
            },
            error=result.error,
        )

    return definition, handler
