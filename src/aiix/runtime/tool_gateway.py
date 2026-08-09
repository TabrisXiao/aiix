"""The tool-execution seam between the agent runtime and the orchestration layer.

Under full inversion, the runtime does not execute side-effecting tools itself. It
asks the orchestration layer to run them and blocks for the result. This module
defines that seam:

- `ToolExecRequest` — the runtime's request to execute one tool.
- `ToolGateway` — the interface the runtime calls to execute a tool.
- `LocalToolGateway` — a direct, in-thread implementation over a `ToolRegistry`.
  It preserves the pre-inversion behavior for callers that run a runtime without
  an orchestrator (tests, scripts, standalone use).

The orchestrated implementation (`BusToolGateway`) lives in `aiix.orchestration`
because it round-trips through the `EventBus`; keeping it out of this module avoids
a runtime→orchestration import cycle.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol

from aiix.runtime.tool_registry import (
    ToolExecutionContext,
    ToolRegistry,
    ToolResult,
)


@dataclass(slots=True)
class ToolExecRequest:
    """Describe one tool the runtime wants the orchestration layer to execute."""

    tool_call_id: str
    tool_name: str
    arguments: dict[str, object] = field(default_factory=dict)
    session_id: str = ""
    agent_id: str = ""
    run_id: str = ""
    workspace: str = ""
    stream_id: str | None = None
    # The originating gateway request id, threaded so the orchestrator can
    # correlate stream frames and nested (subagent) events back to the run.
    request_id: str | None = None


class ToolGateway(Protocol):
    """Execute one tool on behalf of the runtime and return its result."""

    def execute(
        self,
        exec_request: ToolExecRequest,
        *,
        event_sink: Any,
        session_config: dict[str, object] | None,
        cancellation: Any,
    ) -> ToolResult:
        """Run the requested tool and return a normalized result."""


class LocalToolGateway:
    """Execute tools directly, in the calling thread, over a `ToolRegistry`.

    This is the non-orchestrated path: no `EventBus`, no worker hop. It builds
    the same `ToolExecutionContext` the runtime used before inversion, so tool
    streaming and the delegate tool keep working when a runtime runs standalone.
    """

    def __init__(self, tool_registry: ToolRegistry) -> None:
        """Store the registry whose tools this gateway executes."""

        self._tool_registry = tool_registry

    def execute(
        self,
        exec_request: ToolExecRequest,
        *,
        event_sink: Any,
        session_config: dict[str, object] | None,
        cancellation: Any,
    ) -> ToolResult:
        """Execute one tool in-thread and return its result."""

        context = ToolExecutionContext(
            tool_call_id=exec_request.tool_call_id,
            stream_id=exec_request.stream_id,
            emit_stream=(
                (lambda channel, content: event_sink.on_tool_stream(exec_request, channel, content))
                if event_sink is not None
                else None
            ),
            event_sink=event_sink,
            session_id=exec_request.session_id,
            agent_id=exec_request.agent_id,
            run_id=exec_request.run_id,
            workspace=exec_request.workspace,
            session_config=session_config,
            cancellation=cancellation,
            request_id=exec_request.request_id,
        )
        return self._tool_registry.call(exec_request.tool_name, exec_request.arguments, context)
