"""Tool registry for the aiix prototype."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from typing import Any

from aiix.unit import AiixUnit

@dataclass(slots=True)
class ToolDefinition:
    """Describe one tool that the agent runtime may call."""

    name: str
    description: str
    input_schema: dict[str, object]
    requires_confirmation: bool = False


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

    tool_call_id: str
    stream_id: str | None = None
    emit_stream: Callable[[str, str], None] | None = None
    event_sink: Any | None = None
    session_id: str | None = None
    agent_id: str | None = None
    run_id: str | None = None
    workspace: str | None = None
    session_config: dict[str, object] | None = None
    cancellation: Any | None = None
    # Present only for interface-originated direct tool calls. It links tools
    # that create durable objects (such as subagents) back to session history.
    command_call_id: str | None = None
    # The originating gateway request id, so coordination tools (the delegate
    # tool) can thread run correlation into nested subagent runs.
    request_id: str | None = None


@dataclass(slots=True)
class ToolResult:
    """Normalize tool execution output for the runtime."""

    tool_name: str
    success: bool
    return_code: int | None = None
    output: dict[str, object] = field(default_factory=dict)
    error: str | None = None

    def to_dict(self) -> dict[str, object]:
        """Convert the tool result into a plain serializable dictionary."""

        return asdict(self)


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

        self._tools[definition.name] = RegisteredTool(definition=definition, handler=handler)

    def get_definition(self, name: str) -> ToolDefinition | None:
        """Return a tool definition by name if it exists."""

        tool = self._tools.get(name)
        return None if tool is None else tool.definition

    def list_definitions(self) -> list[ToolDefinition]:
        """Return registered tool definitions in a stable order."""

        return [tool.definition for _, tool in sorted(self._tools.items(), key=lambda item: item[0])]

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
        active_context = context or ToolExecutionContext(tool_call_id="tool_call_unknown")
        return tool.handler(payload, active_context)
