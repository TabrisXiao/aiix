"""Domain modules wrapped by the reusable runtime execution shell."""

from __future__ import annotations

from dataclasses import dataclass
import threading
from typing import TYPE_CHECKING, Any, Callable

from aiix.runtime.runtime_object import RuntimeOperationContext

if TYPE_CHECKING:
    from aiix.runtime.agent import AgentRuntime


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


@dataclass(slots=True, frozen=True)
class StandbyToolPayload:
    """Describe one signed operation handled by a standby tool runtime."""

    request: Any


class AgentRuntimeModule:
    """Own one session agent engine inside its `RuntimeObject`."""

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


class StandbyToolModule:
    """Adapt tool dispatch to one persistent session runtime."""

    def __init__(
        self,
        execute: Callable[[RuntimeOperationContext, StandbyToolPayload], Any],
        concurrency_class: Callable[[StandbyToolPayload], str] | None = None,
    ) -> None:
        """Store the tool operation implementation."""

        self._execute = execute
        self._concurrency_class = concurrency_class or (lambda _payload: "exclusive")
        self._class_locks: dict[str, threading.Lock] = {}
        self._class_locks_guard = threading.Lock()

    def run(
        self,
        context: RuntimeOperationContext,
        payload: StandbyToolPayload,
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


class SubagentRuntimeModule:
    """Own one delegated-agent engine inside a one-shot `RuntimeObject`."""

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
