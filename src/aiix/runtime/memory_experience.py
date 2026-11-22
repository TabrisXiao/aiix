"""The turn-end failure sweep: experience the agent learned but did not register.

The agent is asked to register experience itself whenever it works out why
something failed, and it sometimes does not. After each completed main-agent turn
the sweeper looks at that turn's tool results. When one failed and the agent did
not register any experience during the turn, the memory worker reads the turn and
records a lesson only where the cause was identified. Everything runs on the memory
worker, off the turn, and degrades to recording nothing.
"""

from __future__ import annotations

import json
from typing import Any, Callable

from aiix.domain.memory import EXPERIENCE, ExperienceMemory
from aiix.domain.models import MessageRecord
from aiix.orchestration.session_service import SessionService
from aiix.runtime.memory import SimpleMemoryService
from aiix.runtime.memory_tools import (
    MEMORY_REGISTER_DEFINITION,
    MEMORY_SEARCH_DEFINITION,
    MemoryWorker,
    looks_like_secret,
)

# Results that are not something the agent met while doing the work.
_IGNORED_TOOLS = frozenset(
    {MEMORY_REGISTER_DEFINITION.name, MEMORY_SEARCH_DEFINITION.name, "recall_context"}
)
_USER_REJECTION = "User rejected the tool call request."

# Where a subagent's extracted, not yet filed lessons live: its own agent record.
PENDING_LESSONS_KEY = "memory_pending_lessons"
# A subagent whose last turn ended in one of these is done for good.
_FINAL_TURN_STATUSES = frozenset({"completed", "iteration_limit", "failed", "interrupted"})

_TRACE_BUDGET_CHARS = 12000
_USER_CHARS = 1000
_AGENT_CHARS = 1500
_ARGUMENT_CHARS = 300
_RESULT_CHARS = 800


def _result_payload(message: MessageRecord) -> dict[str, Any]:
    try:
        payload = json.loads(message.content)
    except (json.JSONDecodeError, TypeError):
        return {}
    return payload if isinstance(payload, dict) else {}


def is_failed_result(message: MessageRecord) -> bool:
    """Return whether a tool result is a failure the agent met doing the work."""

    if message.kind != "tool_result" or message.name in _IGNORED_TOOLS:
        return False
    payload = _result_payload(message)
    if payload.get("error") == _USER_REJECTION:
        return False
    if payload.get("success") is False:
        return True
    return_code = payload.get("return_code")
    return isinstance(return_code, int) and return_code != 0


def registered_experience(messages: list[MessageRecord]) -> bool:
    """Return whether the agent called `memory_register` for experience."""

    for message in messages:
        if message.role != "agent":
            continue
        for call in message.tool_calls:
            arguments = call.get("arguments")
            if (
                call.get("name") == MEMORY_REGISTER_DEFINITION.name
                and isinstance(arguments, dict)
                and arguments.get("memory_class") == EXPERIENCE
            ):
                return True
    return False


def _render(message: MessageRecord) -> str | None:
    if message.role == "system":
        return None
    if message.kind == "tool_result":
        label = "FAILED result" if is_failed_result(message) else "result"
        return f"[{label} {message.name or 'tool'}] {message.content.strip()[:_RESULT_CHARS]}"
    if message.role == "agent":
        text = message.content.strip()[:_AGENT_CHARS]
        calls = [
            f"{call.get('name', 'tool')}("
            f"{json.dumps(call.get('arguments', {}), ensure_ascii=False)[:_ARGUMENT_CHARS]})"
            for call in message.tool_calls
        ]
        if calls:
            text = f"{text} [calls: {'; '.join(calls)}]".strip()
        return f"[agent] {text}"
    return f"[{message.origin}] {message.content.strip()[:_USER_CHARS]}"


def render_trace(messages: list[MessageRecord]) -> str:
    """Render one turn within budget, keeping its start and its end."""

    lines = [line for line in (_render(message) for message in messages) if line]
    if sum(len(line) + 1 for line in lines) <= _TRACE_BUDGET_CHARS:
        return "\n".join(lines)
    head_budget = _TRACE_BUDGET_CHARS // 3
    head: list[str] = []
    used = 0
    for line in lines:
        if used + len(line) + 1 > head_budget:
            break
        head.append(line)
        used += len(line) + 1
    tail: list[str] = []
    used = 0
    for line in reversed(lines[len(head):]):
        if used + len(line) + 1 > _TRACE_BUDGET_CHARS - head_budget:
            break
        tail.append(line)
        used += len(line) + 1
    tail.reverse()
    omitted = len(lines) - len(head) - len(tail)
    return "\n".join([*head, f"[... {omitted} steps omitted ...]", *tail])


class ExperienceSweeper:
    """Record diagnosed failures the agent did not register as experience.

    Main-agent turns are swept on the memory worker after they complete. A
    subagent's turn is only *extracted*: its lessons are saved in the subagent's
    own agent record, so they survive a restart and stay with the work that taught
    them. Memory is updated from them in the main agent's loop, right before its
    next model call once no subagent of the session is still running, in one
    worker call for all of them. Subagents therefore never write memory, and every
    lesson is filed against the queue as it is at that moment.

    `runtime_live(runtime_id)` says whether a runtime is still alive, so that a
    subagent that died without a final status does not hold filing back.
    """

    def __init__(
        self,
        memory_service: SimpleMemoryService,
        worker: MemoryWorker,
        session_service: SessionService,
        submit: Callable[[Callable[[], None]], None],
        runtime_live: Callable[[str], bool] | None = None,
    ) -> None:
        self._memory = memory_service
        self._worker = worker
        self._sessions = session_service
        self._submit = submit
        self._runtime_live = runtime_live or (lambda _runtime_id: False)

    # -- Main agent -------------------------------------------------------------

    def on_turn_finished(self, session_id: str, runtime_id: str, start_index: int) -> None:
        """Queue the sweep of one completed main-agent turn on the memory worker."""

        self._submit(lambda: self.sweep(session_id, runtime_id, start_index))

    def sweep(self, session_id: str, runtime_id: str, start_index: int) -> int:
        """Sweep one main-agent turn; return how many experiences were stored."""

        prepared = self._prepare(session_id, runtime_id, start_index)
        if prepared is None:
            return 0
        config, turn = prepared
        if registered_experience(turn):
            return 0
        filed = self._worker.sweep_failures(
            config,
            render_trace(turn),
            self._memory.list_items(EXPERIENCE),
        )
        stored = 0
        for entry in filed:
            item = entry.item
            if item is None or looks_like_secret(" ".join(item.to_dict().values())):
                continue
            if self._memory.register(session_id, item, replaces=entry.replaces):
                stored += 1
        return stored

    # -- Subagents --------------------------------------------------------------

    def on_subagent_turn_finished(
        self,
        session_id: str,
        runtime_id: str,
        start_index: int,
    ) -> None:
        """Extract a completed subagent turn's lessons into its own record.

        Runs in the subagent's turn, before its result goes back to the main agent.
        One worker call per turn, and none for a turn without a failure. Memory is
        not touched.
        """

        prepared = self._prepare(session_id, runtime_id, start_index)
        if prepared is None:
            return
        config, turn = prepared
        # Compared with nothing on purpose: the queue is consulted when the main
        # agent files these, not now.
        filed = self._worker.sweep_failures(config, render_trace(turn), [])
        lessons = [
            entry.item.to_dict()
            for entry in filed
            if isinstance(entry.item, ExperienceMemory)
            and not looks_like_secret(" ".join(entry.item.to_dict().values()))
        ]
        if not lessons:
            return
        agent = self._sessions.get_agent(session_id, runtime_id)
        earlier = agent.metadata.get(PENDING_LESSONS_KEY)
        pending = [*earlier, *lessons] if isinstance(earlier, list) else lessons
        self._sessions.update_agent_metadata(
            session_id, runtime_id, {PENDING_LESSONS_KEY: pending}
        )

    def pending_lessons(self, session_id: str) -> dict[str, list[ExperienceMemory]]:
        """Return each subagent's unfiled lessons, by subagent runtime id."""

        try:
            session = self._sessions.get_session(session_id)
        except Exception:  # noqa: BLE001
            return {}
        pending: dict[str, list[ExperienceMemory]] = {}
        for runtime_id, agent in session.agents.items():
            raw = agent.metadata.get(PENDING_LESSONS_KEY)
            if agent.parent_runtime_id is None or not isinstance(raw, list):
                continue
            lessons = []
            for entry in raw:
                if isinstance(entry, dict):
                    try:
                        lessons.append(ExperienceMemory.from_dict(entry))
                    except ValueError:
                        continue
            if lessons:
                pending[runtime_id] = lessons
        return pending

    def subagents_running(self, session_id: str) -> bool:
        """Return whether any subagent of the session may still produce lessons."""

        try:
            session = self._sessions.get_session(session_id)
        except Exception:  # noqa: BLE001
            return False
        for runtime_id, agent in session.agents.items():
            if agent.parent_runtime_id is None:
                continue
            status = agent.metadata.get("conversation_status")
            last = status.get("last_turn_status") if isinstance(status, dict) else None
            if last in _FINAL_TURN_STATUSES:
                continue
            if self._runtime_live(runtime_id):
                return True
        return False

    def ready_to_file(self, session_id: str) -> bool:
        """Return whether subagent lessons wait and every subagent has finished."""

        return bool(self.pending_lessons(session_id)) and not self.subagents_running(
            session_id
        )

    def file_pending(self, session_id: str) -> int:
        """File every pending subagent lesson in one worker call.

        Each subagent's pending list is cleared afterwards, so a lesson is filed at
        most once; a failed call records nothing, like any other memory call.
        Returns how many experiences were stored.
        """

        pending = self.pending_lessons(session_id)
        if not pending or not self._memory.can_write(session_id):
            return 0
        lessons: list[ExperienceMemory] = [
            lesson for runtime_lessons in pending.values() for lesson in runtime_lessons
        ]
        filed = self._worker.file_lessons(
            self._main_config(session_id),
            list(lessons),
            self._memory.list_items(EXPERIENCE),
        )
        for runtime_id in pending:
            self._sessions.update_agent_metadata(
                session_id, runtime_id, {PENDING_LESSONS_KEY: []}
            )
        stored = 0
        for entry in filed or []:
            item = entry.item
            if item is None or looks_like_secret(" ".join(item.to_dict().values())):
                continue
            if self._memory.register(session_id, item, replaces=entry.replaces):
                stored += 1
        return stored

    # -- Internals --------------------------------------------------------------

    def _main_config(self, session_id: str) -> dict[str, Any]:
        try:
            return dict(self._sessions.get_agent_config(session_id))
        except Exception:  # noqa: BLE001
            return {}

    def _prepare(
        self,
        session_id: str,
        runtime_id: str,
        start_index: int,
    ) -> tuple[dict[str, Any], list[MessageRecord]] | None:
        """Return the session config and turn messages when a sweep applies.

        The session's main agent decides: its `enable_memory` switch and model
        apply to its subagents too, whose own config always has memory off.
        """

        if not self._memory.settings.enabled(EXPERIENCE):
            return None
        if not self._memory.can_write(session_id):
            return None
        try:
            agent = self._sessions.get_agent(session_id, runtime_id)
        except Exception:  # noqa: BLE001
            return None
        config = self._main_config(session_id)
        if not bool(config.get("enable_memory", True)):
            return None
        turn = list(agent.messages)[max(start_index, 0):]
        if not any(is_failed_result(message) for message in turn):
            return None
        return config, turn
