"""Domain modules wrapped by the reusable runtime execution shell."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
import threading
from typing import TYPE_CHECKING, Any, Callable

from aiix.runtime.runtime_object import RuntimeOperationContext

if TYPE_CHECKING:
    from aiix.runtime.agent import AgentRuntime
    from aiix.runtime.shell_execution import ShellJobManager


@dataclass(slots=True, frozen=True)
class AgentTurnPayload:
    """Describe one session input handled by its lifetime agent runtime."""

    request: Any
    session_id: str
    # `None` starts a drain-only turn: the runtime was woken because its inbox holds
    # queued work, so the turn has no message of its own to append.
    content: str | None
    role: str = "user"
    origin: str = "user"
    info_id: str | None = None
    # `message` runs a turn; `compact` compacts the context between turns.
    mode: str = "message"


@dataclass(slots=True, frozen=True)
class ShellExecutionPayload:
    """Describe one signed operation handled by a shell execution runtime."""

    request: Any


@dataclass(slots=True, frozen=True)
class InternetAccessPayload:
    """Describe one signed operation handled by the internet access runtime."""

    request: Any


@dataclass(slots=True, frozen=True)
class MemoryPayload:
    """Describe one signed operation handled by the memory runtime."""

    request: Any


class AgentRuntimeModule:
    """Own one session agent engine inside its `RuntimeObject`."""

    class PortDataType(str, Enum):
        """Packages accepted by an agent runtime module."""

        SESSION_INPUT = "agent.session.input"
        UPDATE = "agent.update"

    def __init__(
        self,
        engine: "AgentRuntime",
        execute: Callable[["AgentRuntime", RuntimeOperationContext, AgentTurnPayload], Any],
    ) -> None:
        """Store the agent-turn implementation."""

        self.engine = engine
        self._execute = execute

    def run(
        self,
        context: RuntimeOperationContext,
        payload: AgentTurnPayload,
    ) -> Any:
        """Execute one agent turn through the wrapped engine."""

        return self._execute(self.engine, context, payload)

    def cancel(self, context: RuntimeOperationContext, reason: str) -> None:
        """Rely on the wrapper-owned cancellation token for cooperative stop."""

        _ = (context, reason)

    def close(self, reason: str) -> None:
        """Stop the owned engine when its session runtime terminates."""

        _ = reason
        self.engine.stop()

class ShellExecutionRuntime:
    """Execute shared tools and own every durable shell job in one runtime."""

    class PortDataType(str, Enum):
        """Packages accepted by the shared shell execution runtime module."""

        TOOL_EXEC = "shell_execution.tool.exec"
        UPDATE = "shell_execution.update"

    def __init__(
        self,
        execute: Callable[[RuntimeOperationContext, ShellExecutionPayload], Any],
        shell_jobs: "ShellJobManager",
        concurrency_class: Callable[[ShellExecutionPayload], str] | None = None,
    ) -> None:
        """Store the tool operation implementation."""

        self._execute = execute
        self.shell_jobs = shell_jobs
        self._concurrency_class = concurrency_class or (lambda _payload: "exclusive")
        self._class_locks: dict[str, threading.Lock] = {}
        self._class_locks_guard = threading.Lock()

    def start(self, conduit: Any) -> None:
        """Start the one manager loop after the wrapper has scheduler admission."""

        self.shell_jobs.start(conduit)

    def run(
        self,
        context: RuntimeOperationContext,
        payload: ShellExecutionPayload,
    ) -> Any:
        """Execute one agent-facing tool operation."""

        concurrency_class = self._concurrency_class(payload)
        if concurrency_class == "parallel":
            return self._execute(context, payload)
        with self._class_locks_guard:
            operation_lock = self._class_locks.setdefault(
                concurrency_class,
                threading.Lock(),
            )
        with operation_lock:
            return self._execute(context, payload)

    def cancel(self, context: RuntimeOperationContext, reason: str) -> None:
        """Activate the operation token; shell handlers observe it immediately."""

        _ = reason
        context.cancellation.cancel()

    def close(self, reason: str) -> None:
        """Detach monitoring while leaving durable detached supervisors alive."""

        self.shell_jobs.stop(reason)


class InternetAccessRuntime:
    """Execute bounded parallel internet operations in a dedicated runtime."""

    class PortDataType(str, Enum):
        TOOL_EXEC = "internet_access.tool.exec"
        UPDATE = "internet_access.update"

    def __init__(
        self,
        execute: Callable[[RuntimeOperationContext, InternetAccessPayload], Any],
    ) -> None:
        self._execute = execute

    def run(
        self,
        context: RuntimeOperationContext,
        payload: InternetAccessPayload,
    ) -> Any:
        return self._execute(context, payload)

    def cancel(self, context: RuntimeOperationContext, reason: str) -> None:
        _ = reason
        context.cancellation.cancel()

    def close(self, reason: str) -> None:
        _ = reason


class MemoryRuntime:
    """Execute memory tool operations against the shared memory file.

    One per orchestrator, shared by every session. Registration notes are filed by
    the memory tool service's own background worker, so an operation here only
    validates and queues them; searches answer within the operation.
    """

    class PortDataType(str, Enum):
        TOOL_EXEC = "memory.tool.exec"
        UPDATE = "memory.update"

    def __init__(
        self,
        execute: Callable[[RuntimeOperationContext, MemoryPayload], Any],
    ) -> None:
        self._execute = execute

    def run(
        self,
        context: RuntimeOperationContext,
        payload: MemoryPayload,
    ) -> Any:
        return self._execute(context, payload)

    def cancel(self, context: RuntimeOperationContext, reason: str) -> None:
        _ = reason
        context.cancellation.cancel()

    def close(self, reason: str) -> None:
        _ = reason


class SubagentRuntimeModule:
    """Own one delegated-agent engine inside a one-shot `RuntimeObject`."""

    class PortDataType(str, Enum):
        """Packages accepted by a delegated-agent runtime module."""

        TASK = "subagent.task"
        PROCEED = "subagent.proceed"
        UPDATE = "subagent.update"

    def __init__(
        self,
        engine: "AgentRuntime",
        execute: Callable[["AgentRuntime", RuntimeOperationContext, Any], Any],
    ) -> None:
        """Store the isolated subagent operation implementation."""

        self.engine = engine
        self._execute = execute

    def run(self, context: RuntimeOperationContext, payload: Any) -> Any:
        """Execute the delegated operation once."""

        return self._execute(self.engine, context, payload)

    def cancel(self, context: RuntimeOperationContext, reason: str) -> None:
        """Forward cancellation through the wrapper-owned token."""

        _ = reason
        context.cancellation.cancel()

    def close(self, reason: str) -> None:
        """Stop the owned engine after the one-shot runtime becomes terminal."""

        _ = reason
        self.engine.stop()
