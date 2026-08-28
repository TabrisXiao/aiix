"""The mandatory tool-routing seam used by agent runtimes.

Agent runtimes never execute side-effecting tools directly. They submit a signed
request through a configured gateway; the orchestrated implementation lives in
``aiix.orchestration`` to avoid a runtime-to-orchestration import cycle.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol

from aiix.runtime.tool_registry import ToolResult


@dataclass(slots=True)
class ToolExecRequest:
    """Describe one tool the runtime wants the orchestration layer to execute."""

    tool_name: str
    source_runtime_id: str
    signature: str
    arguments: dict[str, object] = field(default_factory=dict)
    session_id: str = ""
    turn_signature: str = ""
    workspace: str = ""
    stream_id: str | None = None
    # The originating frontend signature, threaded so the orchestrator can
    # correlate stream frames and nested (subagent) events back to the run.
    frontend_signature: str | None = None
    # Trusted routing metadata copied from the registered ToolDefinition.
    runtime_kind: str = "shell_execution"


class ToolGateway(Protocol):
    """Execute one tool on behalf of the runtime and return its result."""

    def execute(
        self,
        exec_request: ToolExecRequest,
        *,
        conduit: Any,
        event_sink: Any,
        session_config: dict[str, object] | None,
        cancellation: Any,
    ) -> ToolResult:
        """Run the requested tool and return a normalized result.

        `conduit` is the caller's own port conduit, handed down from its operation
        context. A gateway routes through it rather than resolving a route from
        `exec_request`, whose `source_runtime_id` only labels the request.
        """


class DisabledToolGateway:
    """Fail fast in read-only compositions that intentionally cannot run tools."""

    def execute(
        self,
        exec_request: ToolExecRequest,
        *,
        conduit: Any = None,
        event_sink: Any,
        session_config: dict[str, object] | None,
        cancellation: Any,
    ) -> ToolResult:
        """Reject execution instead of silently creating a second tool path."""

        _ = (exec_request, conduit, event_sink, session_config, cancellation)
        raise RuntimeError("Tool execution is disabled in this application context.")
