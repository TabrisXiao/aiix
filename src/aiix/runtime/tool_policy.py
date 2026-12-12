"""Tool-call confirmation policy layer for the aiix runtime.

This module gives the runtime one clear place to decide whether a tool call
needs confirmation before execution. The first prototype policy is intentionally
simple and allows all calls, but later versions can centralize richer rules
here without pushing policy checks into the transport or tool code.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Callable, Protocol

from aiix.runtime.shell_tool import SHELL_TOOL_NAME
from aiix.runtime.tool_registry import ToolDefinition


@dataclass(slots=True)
class ToolCallPolicyDecision:
    """Describe how the runtime should treat one requested tool call."""

    requires_confirmation: bool
    confirmation_options: list[str] = field(default_factory=list)
    reason: str | None = None
    on_approved: Callable[[], None] | None = None


# Commands treated as read-only investigation helpers. The set targets both
# cmd.exe (the shell `shell_command` actually spawns on Windows) and common
# Unix tools, so the classifier matches whichever shell is in use. The list is
# intentionally conservative: anything not listed is treated as side-effecting.
READ_ONLY_SHELL_COMMANDS = frozenset(
    {
        # cmd.exe
        "dir",
        "type",
        "more",
        "findstr",
        "where",
        "tree",
        "ver",
        "whoami",
        "hostname",
        # unix
        "ls",
        "cat",
        "grep",
        "egrep",
        "fgrep",
        "rg",
        "find",
        "head",
        "tail",
        "which",
        "pwd",
        "wc",
        "stat",
        "file",
        "less",
        "sort",
        "uniq",
        "nl",
        "cut",
        "basename",
        "dirname",
        "realpath",
        # shared / harmless
        "echo",
        "cd",
        # PowerShell read cmdlets
        "get-content",
        "get-childitem",
        "select-string",
        "get-location",
        "resolve-path",
    }
)

# Operators that imply writing or chaining into something with side effects.
_REDIRECT_PATTERN = re.compile(r"(?<![0-9])>>?|(?<![0-9])<")
_SEGMENT_SPLIT_PATTERN = re.compile(r"\|\||&&|\||;|&")


class ToolCallPolicy(Protocol):
    """Define the interface for deciding tool-call confirmation rules."""

    def evaluate(
        self,
        tool_name: str,
        arguments: dict[str, object],
        tool_definition: ToolDefinition | None,
        *,
        session_id: str | None = None,
    ) -> ToolCallPolicyDecision:
        """Return the confirmation requirements for one tool call.

        `session_id` is the calling agent's session, for rules that remember an
        approval for the rest of a session.
        """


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
        *,
        session_id: str | None = None,
    ) -> ToolCallPolicyDecision:
        """Allow the tool call to execute immediately."""

        _ = session_id
        _ = tool_name
        _ = arguments
        _ = tool_definition
        return ToolCallPolicyDecision(requires_confirmation=False)


class ShellCommandPolicy:
    """Classify shell commands so read-only investigation runs without friction.

    The policy inspects `shell_command` calls and labels each as `read_only` or
    `side_effecting`. Read-only commands always execute directly. Side-effecting
    commands only require confirmation when `confirm_side_effecting` is enabled,
    so the default behavior stays allow-all until the interactive confirmation
    flow (dev-plan Task 11) is implemented. The classification is always exposed
    through the decision `reason` for logging and future hardening.

    The same policy is shared by the major runtime and the subagent runner.
    """

    def __init__(self, confirm_side_effecting: bool = False) -> None:
        """Store whether side-effecting commands should be gated for confirmation."""

        self._confirm_side_effecting = confirm_side_effecting

    def evaluate(
        self,
        tool_name: str,
        arguments: dict[str, object],
        tool_definition: ToolDefinition | None,
        *,
        session_id: str | None = None,
    ) -> ToolCallPolicyDecision:
        """Return the confirmation decision for one tool call."""

        _ = (tool_definition, session_id)
        if tool_name != SHELL_TOOL_NAME:
            return ToolCallPolicyDecision(requires_confirmation=False)

        command = arguments.get("command")
        classification = self.classify_command(command if isinstance(command, str) else "")
        requires_confirmation = (
            classification == "side_effecting" and self._confirm_side_effecting
        )
        return ToolCallPolicyDecision(
            requires_confirmation=requires_confirmation,
            confirmation_options=["approve", "reject"] if requires_confirmation else [],
            reason=f"shell command classified as {classification}",
        )

    @classmethod
    def permits_inspection(cls, command: str) -> bool:
        """Conservative subset for areas that may never request a write."""
        if not command.strip() or any(c in command for c in "\r\n<>;&|$`%^!()"):
            return False
        program, *args = command.strip().split()
        if program.lower() not in READ_ONLY_SHELL_COMMANDS - {"find", "sort", "uniq", "less", "more", "file"}:
            return False
        if any(a.strip("\"'").lower().startswith(("--pre", "--config", "--output", "--exec")) for a in args):
            return False
        return cls().classify_command(command) == "read_only"

    def classify_command(self, command: str) -> str:
        """Classify one shell command string as `read_only` or `side_effecting`.

        The command is split on pipe/chain operators, and every segment's leading
        program name must be in the read-only allowlist. Any output/input
        redirection, or any unknown program, marks the whole command as
        side-effecting. Empty input is treated as side-effecting so blank calls
        never slip through as safe.
        """

        text = command.strip()
        if not text:
            return "side_effecting"
        if _REDIRECT_PATTERN.search(text):
            return "side_effecting"

        for segment in _SEGMENT_SPLIT_PATTERN.split(text):
            tokens = segment.strip().split()
            if not tokens:
                continue
            program = tokens[0].rsplit("/", 1)[-1].rsplit("\\", 1)[-1].lower()
            if program not in READ_ONLY_SHELL_COMMANDS:
                return "side_effecting"
        return "read_only"
