"""Tool-call confirmation policy layer for the aiix runtime.

This module gives the runtime one clear place to decide whether a tool call
needs confirmation before execution. The first prototype policy is intentionally
simple and allows all calls, but later versions can centralize richer rules
here without pushing policy checks into the transport or tool code.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Protocol

from aiix.runtime.tool_registry import ToolDefinition


@dataclass(slots=True)
class ToolCallPolicyDecision:
    """Describe how the runtime should treat one requested tool call."""

    requires_confirmation: bool
    confirmation_options: list[str] = field(default_factory=list)
    reason: str | None = None


class ToolCallPolicy(Protocol):
    """Define the interface for deciding tool-call confirmation rules."""

    def evaluate(
        self,
        tool_name: str,
        arguments: dict[str, object],
        tool_definition: ToolDefinition | None,
    ) -> ToolCallPolicyDecision:
        """Return the confirmation requirements for one tool call."""


class AllowAllToolCallPolicy:
    """Allow all tool calls without requiring user confirmation.

    This is the current prototype behavior. We still route the decision through
    a policy layer now so later changes can tighten confirmation rules without
    refactoring the agent runtime loop again.
    """

    def evaluate(
        self,
        tool_name: str,
        arguments: dict[str, object],
        tool_definition: ToolDefinition | None,
    ) -> ToolCallPolicyDecision:
        """Allow the tool call to execute immediately."""

        _ = tool_name
        _ = arguments
        _ = tool_definition
        return ToolCallPolicyDecision(requires_confirmation=False)
