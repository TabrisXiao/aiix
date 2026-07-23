"""The delegate tool that hands investigation work to a subagent.

This is the only new tool the major agent sees. Its handler runs a subagent in an
isolated context (via `SubagentService`) and returns just the summary, so the
search/read churn never enters the major conversation.
"""

from __future__ import annotations

from aiix.runtime.subagent import SubagentService
from aiix.runtime.tool_registry import ToolDefinition, ToolExecutionContext, ToolResult

DELEGATE_TOOL_NAME = "delegate_to_subagent"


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
            "Delegate a multi-step investigation to a specialized subagent. The "
            "subagent works in an isolated context and returns only a compact "
            "summary, keeping your own context clean. Available subagent types:\n"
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
                "task": {
                    "type": "string",
                    "description": "Self-contained instruction describing what to find out.",
                },
                "context_hints": {
                    "type": "string",
                    "description": "Optional background to focus the subagent.",
                },
            },
            "required": ["subagent_type", "task"],
        },
    )

    def handler(payload: dict[str, object], context: ToolExecutionContext) -> ToolResult:
        """Run the requested subagent and return its summary as a tool result."""

        subagent_type = payload.get("subagent_type")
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

        context_hints = payload.get("context_hints")
        if not isinstance(context_hints, str):
            context_hints = None

        result = subagent_service.run(
            subagent_type=subagent_type.strip(),
            task=task,
            context_hints=context_hints,
            session_config=context.session_config,
            event_sink=context.event_sink,
            parent_session_id=context.session_id or "",
            parent_run_id=context.run_id or "",
            parent_tool_call_id=context.tool_call_id,
            cancellation=context.cancellation,
            request_id=context.request_id,
        )
        return ToolResult(
            tool_name=DELEGATE_TOOL_NAME,
            success=result.success,
            output={
                "subagent_type": result.subagent_type,
                "summary": result.summary,
                "references": result.references,
                "confidence": result.confidence,
            },
            error=result.error,
        )

    return definition, handler
