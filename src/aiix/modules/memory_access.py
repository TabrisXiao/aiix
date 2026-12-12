"""Restrict transcript reads to the target of an admitted memory tool."""

from contextvars import ContextVar
from threading import Lock

from aiix.runtime.tool_policy import ToolCallPolicyDecision
from aiix.runtime.tool_registry import ToolResult


class MemoryAccess:
    """Share a decision between the main tool policy and the executing registry."""

    def __init__(self, inner, sessions):
        self.inner = inner
        self._sessions = sessions
        self._approved = set()
        self._lock = Lock()
        self._target = ContextVar("memory_transcript", default=None)
        self.resolve = None

    def _destination(self, name, arguments):
        if self.resolve:
            return self.resolve(name, dict(arguments))
        return None

    def evaluate(self, tool_name, arguments, tool_definition, *, session_id=None):
        target = self._destination(tool_name, arguments)
        if not target or target == session_id:
            return self.inner.evaluate(tool_name, arguments, tool_definition, session_id=session_id)
        with self._lock:
            required = (session_id, target) not in self._approved
        if not required:
            return ToolCallPolicyDecision(requires_confirmation=False)
        def approved():
            with self._lock:
                self._approved.add((session_id, target))

        return ToolCallPolicyDecision(
            requires_confirmation=True,
            on_approved=approved,
            confirmation_options=["approve", "reject"],
            reason=f"recall an earlier conversation ({target})",
        )

    def execute(self, registry, name, arguments, context):
        # Only the orchestrator's admitted operation reaches this handler.
        target = self._destination(name, arguments)
        if target:
            with self._lock:
                if (context.session_id, target) not in self._approved and target != context.session_id:
                    return ToolResult(tool_name=name, success=False, error="Transcript read requires approval.")
        token = self._target.set(target)
        try:
            return registry.call(name, arguments, context)
        finally:
            self._target.reset(token)

    def transcript(self, target):
        if not target or self._target.get() != target:
            raise PermissionError("Transcript read outside the approved tool operation.")
        return self._sessions.get_session(target)
