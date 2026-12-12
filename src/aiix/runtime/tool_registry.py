"""Tool registry for the aiix prototype."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from aiix.unit import AiixUnit

@dataclass(slots=True)
class ToolDefinition:
    """Describe one tool that the agent runtime may call."""

    name: str
    description: str
    input_schema: dict[str, object]
    requires_confirmation: bool = False
    concurrency_class: str = "exclusive"
    argument_defaults: dict[str, object] = field(default_factory=dict)
    workspace_argument: str | None = None
    # Coordination tools can be available to an agent runtime without becoming
    # interface commands. Direct calls always originate as the session's main agent,
    # so exposing a subagent-only lifecycle control there would be misleading.
    direct_callable: bool = True
    # Working areas opt into groups, so a quarantined area can receive a deliberately
    # tiny capability surface even when its AgentRuntime shares a definition catalog.
    tool_group: str = "local"
    # Execution is routed by this trusted definition, never by model arguments.
    runtime_kind: str = "shell_execution"
    guidance: str | None = None


@dataclass(slots=True)
class ToolExecutionContext:
    """Carry runtime context that a tool may use during execution.

    Tools stay transport-agnostic. They only know they may emit streamed output
    through the provided callback, while the caller decides how to surface it.

    The optional run-correlation fields let coordination tools (such as the
    delegate tool) spawn nested work and emit nested events without the runtime
    loop needing to know about those tools specifically. They are typed loosely
    to avoid importing the runtime event-sink protocol here and creating an
    import cycle.
    """

    signature: str
    stream_id: str | None = None
    emit_stream: Callable[[str, str], None] | None = None
    event_sink: Any | None = None
    session_id: str | None = None
    turn_signature: str | None = None
    workspace: str | None = None
    session_config: dict[str, object] | None = None
    cancellation: Any | None = None
    # Present only for interface-originated direct tool calls. It links tools
    # that create durable objects (such as subagents) back to session history.
    command_call_id: str | None = None
    # The originating frontend signature, so coordination tools (the delegate
    # tool) can thread turn correlation into nested subagent execution.
    frontend_signature: str | None = None
    # Runtime routing identity for coordination tools that create child work.
    runtime_id: str | None = None
    source_runtime_id: str | None = None
    # The executing runtime's own port conduit, handed down from its operation
    # context. A tool that needs to reach another runtime — currently a subagent —
    # asks this for a port rather than being given a registry to search. Typed loosely
    # for the same reason as the fields above: naming `RuntimeConduit` here would
    # close an import cycle.
    conduit: Any | None = None
    # The executing runtime's own request controller. A tool that asks another runtime
    # something files the request here and waits on it, so a query follows the same
    # request/update path as every other cross-runtime exchange rather than reaching
    # into the other runtime's object. Typed loosely for the same reason as `conduit`.
    requests: Any | None = None
    # The session's own workspace. It differs from `workspace` only for an agent
    # whose module area gave it a workspace of its own (a librarian's desk).
    session_workspace: str | None = None


@dataclass(slots=True)
class ToolResult:
    """Normalize tool execution output for the runtime."""

    tool_name: str
    success: bool
    return_code: int | None = None
    output: dict[str, object] = field(default_factory=dict)
    error: str | None = None
    agent_payload: dict[str, object] | None = field(default=None, repr=False)
    conversation_user_message: str | None = field(default=None, repr=False)
    yield_after_append: bool = field(default=False, repr=False)
    after_append: Callable[[], None] | None = field(default=None, repr=False)

    def to_dict(self) -> dict[str, object]:
        """Convert the tool result into a plain serializable dictionary."""

        return {
            "tool_name": self.tool_name,
            "success": self.success,
            "return_code": self.return_code,
            "output": dict(self.output),
            "error": self.error,
        }

    def to_agent_dict(self) -> dict[str, object]:
        """Return the concise result projection placed in model context."""

        if self.agent_payload is not None:
            return dict(self.agent_payload)

        payload: dict[str, object] = {
            "tool_name": self.tool_name,
            "success": self.success,
        }
        if self.return_code is not None:
            payload["return_code"] = self.return_code
        if self.output:
            payload["output"] = dict(self.output)
        if self.error:
            payload["error"] = self.error
        return payload


@dataclass(slots=True)
class RegisteredTool:
    """Pair a tool definition with its execution handler."""

    definition: ToolDefinition
    handler: Callable[[dict[str, object], ToolExecutionContext], ToolResult]


class ToolRegistry(AiixUnit):
    """Register tools that the agent runtime can call.

    The prototype keeps the registry lightweight but still stores metadata so
    the model/runtime can inspect available tools later.
    """

    def __init__(self) -> None:
        """Initialize an empty tool registry."""

        super().__init__()
        self._tools: dict[str, RegisteredTool] = {}
        self.start()

    def register(
        self,
        definition: ToolDefinition,
        handler: Callable[[dict[str, object], ToolExecutionContext], ToolResult],
    ) -> None:
        """Register a tool under its stable definition name."""

        if definition.name in self._tools:
            raise ValueError(f"Tool is already registered: {definition.name}")
        self._tools[definition.name] = RegisteredTool(definition=definition, handler=handler)

    def get_definition(self, name: str) -> ToolDefinition | None:
        """Return a tool definition by name if it exists."""

        tool = self._tools.get(name)
        return None if tool is None else tool.definition

    def list_definitions(self) -> list[ToolDefinition]:
        """Return registered tool definitions in a stable order."""

        return [tool.definition for _, tool in sorted(self._tools.items(), key=lambda item: item[0])]

    def resolve_arguments(
        self,
        name: str,
        arguments: dict[str, object],
        *,
        workspace: str | None = None,
    ) -> dict[str, object]:
        """Return the effective arguments after tool-owned defaults are applied."""

        registered = self._tools.get(name)
        if registered is None:
            return dict(arguments)
        definition = registered.definition
        resolved = dict(definition.argument_defaults)
        resolved.update(arguments)
        workspace_argument = definition.workspace_argument
        if (
            workspace_argument
            and workspace
            and not (
                isinstance(resolved.get(workspace_argument), str)
                and str(resolved[workspace_argument]).strip()
            )
        ):
            resolved[workspace_argument] = workspace
        return resolved

    def call(
        self,
        name: str,
        payload: dict[str, object],
        context: ToolExecutionContext | None = None,
    ) -> ToolResult:
        """Run one registered tool or raise a clear lookup error."""

        tool = self._tools.get(name)
        if tool is None:
            raise KeyError(f"Unknown tool: {name}")
        active_context = context or ToolExecutionContext(signature="sig_tool_unknown")
        return tool.handler(payload, active_context)
