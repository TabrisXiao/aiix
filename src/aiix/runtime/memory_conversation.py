"""Conversation memory: recording earlier conversations and recalling their context.

Conversation memory holds the abstract of a recent conversation topic and a `ref`
that points back into the session that produced it:

- `<session_id>#<topic_id>` for a topic of a topic-engine session;
- `<session_id>@<first_info_id>..<last_info_id>` for a stretch of a normal-engine
  session.

Topics are recorded when they fold, from the topic engine's own title and abstract,
with no extra model call. When a session ends (another session takes over, the
session is stopped, or the orchestrator shuts down) a topic-engine session records
its active topic, and a normal-engine session has its new messages summarized with
the topic-close prompt.

`recall_context(ref)` reads the referenced transcript back for the agent. The user
approves it through the tool confirmation flow once per recalled session within the
current session. A referenced session that no longer exists yields
`context is removed`.
"""

from __future__ import annotations

import threading
from typing import Any, Callable

from aiix.domain.memory import CONVERSATION, ConversationMemory
from aiix.domain.models import MessageRecord, SessionRecord
from aiix.domain.protocol import utc_now_iso
from aiix.domain.context_graph import TopicNode
from aiix.orchestration.session_service import SessionService
from aiix.orchestration.topic_service import FoldedTopic, TopicService
from aiix.runtime.memory import HISTORICAL_NOTE, SimpleMemoryService, candidate_class
from aiix.runtime.memory_tools import (
    MEMORY_RUNTIME_KIND,
    MEMORY_TOOL_GROUP,
    MemoryWorker,
    looks_like_secret,
)
from aiix.runtime.tool_policy import ToolCallPolicy, ToolCallPolicyDecision
from aiix.runtime.tool_registry import ToolDefinition, ToolExecutionContext, ToolResult
from aiix.runtime.topic_classifier import TopicSummarizer

RECALL_CONTEXT_TOOL = "recall_context"
CONTEXT_REMOVED = "context is removed"
# Where the last recorded normal-engine stretch ended, in the session's metadata.
RECORDED_THROUGH_KEY = "memory_conversation_through"
DEFAULT_SESSION_TITLE = "New Session"

_RECALL_BUDGET_CHARS = 24000
_MESSAGE_CHARS = 2000
_TOOL_RESULT_CHARS = 500
# A stretch with fewer user messages than this is too thin to remember.
_MIN_USER_MESSAGES = 2

RECALL_CONTEXT_DEFINITION = ToolDefinition(
    name=RECALL_CONTEXT_TOOL,
    description=(
        "Read the transcript of an earlier conversation listed under Recent "
        "conversations, by its `ref`. The user must agree before the first recall "
        "from each earlier session. The transcript may be outdated."
    ),
    input_schema={
        "type": "object",
        "properties": {"ref": {"type": "string"}},
        "required": ["ref"],
    },
    direct_callable=False,
    tool_group=MEMORY_TOOL_GROUP,
    runtime_kind=MEMORY_RUNTIME_KIND,
)


def parse_ref(ref: str) -> tuple[str, str | None, tuple[str, str] | None] | None:
    """Split a conversation ref into session id and topic id or message range."""

    text = ref.strip()
    if "#" in text:
        session_id, _, topic_id = text.partition("#")
        if session_id and topic_id:
            return session_id, topic_id, None
        return None
    if "@" in text:
        session_id, _, span = text.partition("@")
        first, separator, last = span.partition("..")
        if session_id and separator and first and last:
            return session_id, None, (first, last)
    return None


def ref_session(ref: str) -> str | None:
    """Return the session a conversation ref points into."""

    parsed = parse_ref(ref)
    return parsed[0] if parsed is not None else None


class ConversationMemoryRecorder:
    """Record conversation memory and serve `recall_context`.

    `submit` runs work on the memory worker, off every agent turn. With a
    `worker`, the memory candidates a folding topic's summary marked are filed
    through it as well: the worker adds, updates, or rejects each one, and the
    candidate's status records the outcome.
    """

    def __init__(
        self,
        memory_service: SimpleMemoryService,
        session_service: SessionService,
        topic_service: TopicService,
        summarizer: TopicSummarizer,
        submit: Callable[[Callable[[], None]], None],
        worker: MemoryWorker | None = None,
    ) -> None:
        self._worker = worker
        self._memory = memory_service
        self._sessions = session_service
        self._topics = topic_service
        self._summarizer = summarizer
        self._submit = submit
        self._approvals: set[tuple[str, str]] = set()
        self._approvals_lock = threading.Lock()

    # -- Recording --------------------------------------------------------------

    def on_topic_folded(self, folded: FoldedTopic) -> None:
        """Record a topic that just folded, from its existing title and abstract."""

        if not self._memory_enabled(folded.session_id):
            return
        abstract = folded.abstract.strip() or folded.goal.strip()
        if abstract:
            self._memory.register(
                folded.session_id,
                ConversationMemory(
                    title=folded.title.strip(),
                    abstract=abstract,
                    ref=f"{folded.session_id}#{folded.topic_id}",
                ),
            )
        if self._worker is not None and self._memory.can_write(folded.session_id):
            self._submit(
                lambda: self.promote_candidates(folded.session_id, folded.topic_id)
            )

    def promote_candidates(self, session_id: str, topic_id: str) -> int:
        """File one folded topic's pending candidates through the worker."""

        if self._worker is None:
            return 0
        config = self._main_config(session_id)
        promoted = 0
        for owner_id, candidate in self._topics.collect_candidate_memories(session_id):
            if owner_id != topic_id:
                continue
            memory_class = candidate_class(candidate.kind)
            if not self._memory.settings.enabled(memory_class):
                continue
            if not self._memory.can_write(session_id):
                # The lease moved on; leave the rest as candidates.
                return promoted
            filed = self._worker.file_note(
                config,
                memory_class,
                candidate.content,
                self._memory.list_items(memory_class),
            )
            item = filed.item
            if item is None or looks_like_secret(" ".join(item.to_dict().values())):
                status = "rejected"
            elif self._memory.register(session_id, item, replaces=filed.replaces):
                status = "promoted"
                promoted += 1
            else:
                continue
            self._topics.set_candidate_status(
                session_id, topic_id=owner_id, content=candidate.content, status=status
            )
        return promoted

    def session_ended(self, session_id: str | None) -> None:
        """Queue the end-of-session record for `session_id` on the memory worker."""

        if session_id:
            self._submit(lambda: self.record_session(session_id))

    def record_session(self, session_id: str) -> None:
        """Record what an ending session holds that is not remembered yet."""

        try:
            session = self._sessions.get_session(session_id)
        except Exception:  # noqa: BLE001
            return
        if not self._memory_enabled(session_id):
            return
        if self._topics.is_topic_session(session_id):
            self._record_active_topic(session)
        else:
            self._record_stretch(session)

    def _record_active_topic(self, session: SessionRecord) -> None:
        state = session.main_context_graph()
        node = state.focus_node() if state is not None else None
        if node is None or not self._topics.thread_indices(session, node.node_id):
            return
        abstract = node.abstract.strip() or node.summary.goal.strip()
        if not abstract:
            return
        self._memory.register_as_process(
            ConversationMemory(
                title=node.title.strip(),
                abstract=abstract,
                ref=f"{session.session_id}#{node.node_id}",
            )
        )

    def _record_stretch(self, session: SessionRecord) -> None:
        messages = self._topics.main_messages(session)
        through = session.session_metadata.get(RECORDED_THROUGH_KEY)
        start = 0
        if isinstance(through, str):
            for index, message in enumerate(messages):
                if message.sys.info_id == through:
                    start = index + 1
                    break
        # System notes (such as the runtime environment) are not conversation.
        stretch = [message for message in messages[start:] if message.role != "system"]
        user_messages = [
            message
            for message in stretch
            if message.role == "user" and message.origin == "user"
        ]
        if len(user_messages) < _MIN_USER_MESSAGES:
            return
        node = TopicNode(
            node_id="session",
            title=session.title,
            abstract="",
            status="folded",
            created_at=utc_now_iso(),
            updated_at=utc_now_iso(),
        )
        summary = self._summarizer.summarize(
            node=node,
            thread=stretch,
            session_config=self._main_config(session.session_id),
        )
        if summary is None:
            return
        abstract = summary.abstract.strip() or summary.goal.strip()
        if not abstract:
            return
        title = session.title.strip()
        if not title or title == DEFAULT_SESSION_TITLE:
            title = summary.goal.strip()[:80]
        first, last = stretch[0].sys.info_id, stretch[-1].sys.info_id
        stored = self._memory.register_as_process(
            ConversationMemory(
                title=title,
                abstract=abstract,
                ref=f"{session.session_id}@{first}..{last}",
            )
        )
        if stored:
            self._sessions.update_session_metadata(
                session.session_id, {RECORDED_THROUGH_KEY: last}
            )

    # -- Recall -----------------------------------------------------------------

    def needs_confirmation(self, session_id: str | None, ref: str) -> bool:
        """Return whether recalling `ref` from `session_id` must ask the user."""

        target = ref_session(ref)
        if not session_id or target is None or target == session_id:
            # Malformed refs and the session's own context are refused by the tool,
            # so there is nothing to approve.
            return False
        with self._approvals_lock:
            return (session_id, target) not in self._approvals

    def recall_context(
        self,
        arguments: dict[str, object],
        context: ToolExecutionContext,
    ) -> ToolResult:
        """Return the transcript an earlier conversation's ref points to."""

        ref = str(arguments.get("ref", "")).strip()
        session_id = context.session_id or ""
        if not self._memory_enabled(session_id):
            return _failed("Memory is turned off for this session.")
        if not self._memory.settings.enabled(CONVERSATION):
            return _failed("The 'conversation' memory class is turned off.")
        parsed = parse_ref(ref)
        if parsed is None:
            return _failed(f"'{ref}' is not a conversation ref.")
        target_id, topic_id, span = parsed
        if target_id == session_id:
            return _failed("That conversation is this session; it is already in context.")
        # The call reached execution, so the user approved it or it needed no
        # approval: later recalls from the same earlier session do not ask again.
        with self._approvals_lock:
            self._approvals.add((session_id, target_id))
        records = self._resolve(target_id, topic_id, span)
        if records is None:
            return _failed(CONTEXT_REMOVED)
        self._memory.touch(session_id, CONVERSATION, ref)
        transcript, omitted = _render(records)
        return ToolResult(
            tool_name=RECALL_CONTEXT_TOOL,
            success=True,
            output={
                "ref": ref,
                "note": HISTORICAL_NOTE,
                "omitted_messages": omitted,
                "transcript": transcript,
            },
        )

    def _resolve(
        self,
        session_id: str,
        topic_id: str | None,
        span: tuple[str, str] | None,
    ) -> list[MessageRecord] | None:
        try:
            session = self._sessions.get_session(session_id)
        except Exception:  # noqa: BLE001
            return None
        if topic_id is not None:
            state = session.main_context_graph()
            if state is None or state.topic(topic_id) is None:
                return None
            records = self._topics.thread_records(session, topic_id)
            return records or None
        messages = self._topics.main_messages(session)
        positions = {message.sys.info_id: index for index, message in enumerate(messages)}
        first, last = span or ("", "")
        if first not in positions or last not in positions:
            return None
        start, end = positions[first], positions[last]
        if end < start:
            return None
        return messages[start : end + 1]

    # -- Internals --------------------------------------------------------------

    def _main_config(self, session_id: str) -> dict[str, Any]:
        try:
            return dict(self._sessions.get_agent_config(session_id))
        except Exception:  # noqa: BLE001
            return {}

    def _memory_enabled(self, session_id: str) -> bool:
        return bool(self._main_config(session_id).get("enable_memory", True))


class RecallConfirmationPolicy:
    """Ask the user before the first `recall_context` into each earlier session.

    Every other call is decided by the wrapped policy.
    """

    def __init__(self, inner: ToolCallPolicy, recorder: ConversationMemoryRecorder) -> None:
        self._inner = inner
        self._recorder = recorder

    def evaluate(
        self,
        tool_name: str,
        arguments: dict[str, object],
        tool_definition: ToolDefinition | None,
        *,
        session_id: str | None = None,
    ) -> ToolCallPolicyDecision:
        if tool_name != RECALL_CONTEXT_TOOL:
            return self._inner.evaluate(
                tool_name, arguments, tool_definition, session_id=session_id
            )
        ref = str(arguments.get("ref", ""))
        if not self._recorder.needs_confirmation(session_id, ref):
            return ToolCallPolicyDecision(requires_confirmation=False)
        return ToolCallPolicyDecision(
            requires_confirmation=True,
            confirmation_options=["approve", "reject"],
            reason=f"recall an earlier conversation ({ref_session(ref)})",
        )


def _render_message(message: MessageRecord) -> str:
    if message.kind == "tool_result":
        label = f"tool result ({message.name or 'tool'})"
        text = message.content.strip()[:_TOOL_RESULT_CHARS]
    else:
        label = "user" if message.role == "user" and message.origin == "user" else (
            message.origin if message.role == "user" else message.role
        )
        text = message.content.strip()[:_MESSAGE_CHARS]
        if message.role == "agent" and message.tool_calls:
            names = ", ".join(
                str(call.get("name", "tool")) for call in message.tool_calls
            )
            text = f"{text} [called: {names}]".strip()
    return f"[{label}] {text}"


def _render(records: list[MessageRecord]) -> tuple[str, int]:
    """Render records within budget: the opening third and the closing rest."""

    rendered = [_render_message(record) for record in records if record.role != "system"]
    if sum(len(line) + 1 for line in rendered) <= _RECALL_BUDGET_CHARS:
        return "\n".join(rendered), 0
    head_budget = _RECALL_BUDGET_CHARS // 3
    head: list[str] = []
    used = 0
    for line in rendered:
        if used + len(line) + 1 > head_budget:
            break
        head.append(line)
        used += len(line) + 1
    tail: list[str] = []
    used = 0
    for line in reversed(rendered[len(head):]):
        if used + len(line) + 1 > _RECALL_BUDGET_CHARS - head_budget:
            break
        tail.append(line)
        used += len(line) + 1
    tail.reverse()
    omitted = len(rendered) - len(head) - len(tail)
    marker = f"[... {omitted} messages omitted ...]"
    return "\n".join([*head, marker, *tail]), omitted


def _failed(error: str) -> ToolResult:
    return ToolResult(tool_name=RECALL_CONTEXT_TOOL, success=False, error=error)
