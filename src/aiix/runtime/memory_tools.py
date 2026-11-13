"""Memory tools: `memory_register` and `memory_search`, served by the memory runtime.

The main agent decides what is worth remembering and calls `memory_register` with
a rough note. The memory worker, on the session's own model, files the note into
its class: it shapes the item, compares it with the class queue (add, update, or
skip), and refuses anything that looks like a secret. Registration is queued and
runs off the agent's turn, so it never slows or fails one.

`memory_search` answers synchronously: an exact key match first, then a model match
over the class queue, then a lexical fallback when the model call fails. Hits move
to the top of their queue when the searching session holds the write lease.
"""

from __future__ import annotations

import json
import queue
import re
import threading
from dataclasses import dataclass
from typing import Any, Callable

from aiix.config.prompt_collection import PromptCollection
from aiix.domain.memory import (
    BEHAVIOR,
    EXPERIENCE,
    KEY_INFO,
    TERMS,
    MemoryItem,
    parse_memory_item,
)
from aiix.runtime.memory import HISTORICAL_NOTE, SimpleMemoryService
from aiix.runtime.model_gateway import ModelGateway, ModelMessage
from aiix.runtime.tool_registry import (
    ToolDefinition,
    ToolExecutionContext,
    ToolRegistry,
    ToolResult,
)
from aiix.runtime.topic_classifier import extract_json_object
from aiix.unit import AiixUnit

MEMORY_RUNTIME_KIND = "memory"
MEMORY_TOOL_GROUP = "memory"

REGISTER_CLASSES = (EXPERIENCE, KEY_INFO, TERMS, BEHAVIOR)
# Behavior is always in the prompt and conversation abstracts are too, so only the
# search-recalled classes are searchable.
SEARCH_CLASSES = (EXPERIENCE, KEY_INFO, TERMS)

_MAX_NOTE_CHARS = 2000
_MAX_QUERY_CHARS = 500
_MAX_MATCHES = 5

MEMORY_REGISTER_DEFINITION = ToolDefinition(
    name="memory_register",
    description=(
        "Remember something across conversations. Write a short note; it is filed "
        "into the class in the background. Classes: `experience` (a lesson from "
        "finishing a task, or a failure whose cause you identified), `key_info` (a "
        "decision the user gave you, an instruction for a kind of task, or a detail "
        "the user wants kept), `terms` (what a word or acronym means to this user), "
        "`behavior` (how the user wants you to work). Never include secrets."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "memory_class": {"type": "string", "enum": list(REGISTER_CLASSES)},
            "note": {"type": "string"},
        },
        "required": ["memory_class", "note"],
    },
    concurrency_class="parallel",
    direct_callable=False,
    tool_group=MEMORY_TOOL_GROUP,
    runtime_kind=MEMORY_RUNTIME_KIND,
)

MEMORY_SEARCH_DEFINITION = ToolDefinition(
    name="memory_search",
    description=(
        "Search memory from earlier conversations. Use `key_info` before asking the "
        "user for information you are missing, `terms` before asking what a word "
        "means, and `experience` before non-trivial work or after a failure. "
        "Results may be outdated; confirm with the user when it matters."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "memory_class": {"type": "string", "enum": list(SEARCH_CLASSES)},
            "query": {"type": "string"},
        },
        "required": ["memory_class", "query"],
    },
    concurrency_class="parallel",
    direct_callable=False,
    tool_group=MEMORY_TOOL_GROUP,
    runtime_kind=MEMORY_RUNTIME_KIND,
)

MEMORY_TOOL_DEFINITIONS = (MEMORY_REGISTER_DEFINITION, MEMORY_SEARCH_DEFINITION)

# Shapes that are almost certainly credentials. The worker prompt also refuses
# secrets; this check holds even when a model does not.
_SECRET_PATTERNS = (
    re.compile(r"\bsk-[A-Za-z0-9_-]{16,}"),
    re.compile(r"\b(?:ghp|gho|ghs|github_pat)_[A-Za-z0-9_]{20,}"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bxox[abpr]-[A-Za-z0-9-]{10,}"),
    re.compile(
        r"(?i)\b(?:password|passwd|secret|token|api[_ -]?key)\b\s*[:=]\s*\S{6,}"
    ),
)


def looks_like_secret(text: str) -> bool:
    """Return whether `text` contains something shaped like a credential."""

    return any(pattern.search(text) for pattern in _SECRET_PATTERNS)


def _item_text(item: MemoryItem) -> str:
    return " ".join(item.to_dict().values())


def _numbered(items: list[MemoryItem]) -> str:
    if not items:
        return "(none)"
    return "\n".join(
        f"{index}. {json.dumps(item.to_dict(), ensure_ascii=False)}"
        for index, item in enumerate(items, start=1)
    )


_TOKEN = re.compile(r"[A-Za-z0-9_]{3,}")


def lexical_matches(query: str, items: list[MemoryItem]) -> list[int]:
    """Rank items by shared words with the query.

    Used when the model is unavailable, and by topic memory attachment, which must
    spend no inference.
    """

    wanted = {token.casefold() for token in _TOKEN.findall(query)}
    scored = []
    for index, item in enumerate(items):
        found = {token.casefold() for token in _TOKEN.findall(_item_text(item))}
        overlap = len(wanted & found)
        if overlap:
            scored.append((-overlap, index))
    return [index for _, index in sorted(scored)[:_MAX_MATCHES]]


@dataclass(slots=True, frozen=True)
class FiledMemory:
    """One worker decision for a registration note."""

    item: MemoryItem | None
    replaces: str | None = None


class MemoryWorker:
    """Make the model calls behind registration and search.

    Both calls use the session's own model and a strict-JSON internal prompt, and
    both degrade instead of raising: a failed registration call files a text-shaped
    note as written when the class allows it, and a failed search call falls back
    to a lexical match.
    """

    def __init__(
        self,
        model_gateway: ModelGateway,
        prompt_collection: PromptCollection | None = None,
    ) -> None:
        self._model_gateway = model_gateway
        self._prompts = prompt_collection or PromptCollection()

    def _complete(
        self,
        session_config: dict[str, Any],
        prompt_name: str,
        user_prompt: str,
    ) -> dict[str, Any] | None:
        try:
            response = self._model_gateway.complete_for_session(
                session_config=dict(session_config),
                messages=[ModelMessage(role="user", content=user_prompt)],
                tools=[],
                system_prompt=self._prompts.assemble_prompt_chain([prompt_name]),
            )
        except Exception:  # noqa: BLE001 - memory work never fails the caller
            return None
        return extract_json_object(response.content or "")

    def file_note(
        self,
        session_config: dict[str, Any],
        memory_class: str,
        note: str,
        existing: list[MemoryItem],
    ) -> FiledMemory:
        """Turn one note into an item of `memory_class`, or decide to skip it."""

        decision = self._complete(
            session_config,
            "internal/memory_register",
            f"Class: {memory_class}\n\nExisting items:\n{_numbered(existing)}\n\n"
            f"Note:\n{note}",
        )
        if decision is None:
            # Without the model only a text-shaped class can be filed faithfully.
            if memory_class in (KEY_INFO, BEHAVIOR):
                return FiledMemory(parse_memory_item(memory_class, {"text": note}))
            return FiledMemory(None)
        if str(decision.get("action", "")).lower() not in ("add", "update"):
            return FiledMemory(None)
        raw_item = decision.get("item")
        if not isinstance(raw_item, dict):
            return FiledMemory(None)
        try:
            item = parse_memory_item(memory_class, raw_item)
        except ValueError:
            return FiledMemory(None)
        replaces = None
        raw_replaces = decision.get("replaces")
        if isinstance(raw_replaces, int) and 1 <= raw_replaces <= len(existing):
            replaces = existing[raw_replaces - 1].key()
        return FiledMemory(item, replaces)

    def match(
        self,
        session_config: dict[str, Any],
        memory_class: str,
        query: str,
        items: list[MemoryItem],
    ) -> list[int]:
        """Return the indexes of `items` relevant to `query`, most relevant first."""

        decision = self._complete(
            session_config,
            "internal/memory_search",
            f"Class: {memory_class}\n\nItems:\n{_numbered(items)}\n\nQuery:\n{query}",
        )
        raw_matches = decision.get("matches") if decision is not None else None
        if not isinstance(raw_matches, list):
            return lexical_matches(query, items)
        matches: list[int] = []
        for value in raw_matches:
            if isinstance(value, int) and 1 <= value <= len(items):
                index = value - 1
                if index not in matches:
                    matches.append(index)
        return matches[:_MAX_MATCHES]

    def sweep_failures(
        self,
        session_config: dict[str, Any],
        trace: str,
        existing: list[MemoryItem],
    ) -> list[FiledMemory]:
        """Extract diagnosed-failure lessons from one turn's trace, if any."""

        decision = self._complete(
            session_config,
            "internal/memory_experience_sweep",
            f"Existing experience items:\n{_numbered(existing)}\n\nTurn:\n{trace}",
        )
        return _parse_experiences(decision, existing, limit=3)

    def file_lessons(
        self,
        session_config: dict[str, Any],
        lessons: list[MemoryItem],
        existing: list[MemoryItem],
    ) -> list[FiledMemory] | None:
        """File new lessons against the experience queue in one call.

        Returns `None` when the call failed, so the caller can tell a failure from
        a decision to keep nothing.
        """

        decision = self._complete(
            session_config,
            "internal/memory_experience_file",
            f"Existing experience items:\n{_numbered(existing)}\n\n"
            f"New lessons:\n{_numbered(lessons)}",
        )
        if decision is None or not isinstance(decision.get("experiences"), list):
            return None
        return _parse_experiences(decision, existing, limit=len(lessons))


def _parse_experiences(
    decision: dict[str, Any] | None,
    existing: list[MemoryItem],
    *,
    limit: int,
) -> list[FiledMemory]:
    """Read an `{"experiences": [...]}` reply into filed experience items."""

    raw_items = decision.get("experiences") if decision is not None else None
    if not isinstance(raw_items, list):
        return []
    filed: list[FiledMemory] = []
    for raw in raw_items[: max(limit, 0)]:
        if not isinstance(raw, dict):
            continue
        if str(raw.get("action", "add")).lower() not in ("add", "update"):
            continue
        item_payload = raw.get("item")
        if not isinstance(item_payload, dict):
            continue
        try:
            item = parse_memory_item(EXPERIENCE, item_payload)
        except ValueError:
            continue
        replaces = None
        raw_replaces = raw.get("replaces")
        if isinstance(raw_replaces, int) and 1 <= raw_replaces <= len(existing):
            replaces = existing[raw_replaces - 1].key()
        filed.append(FiledMemory(item, replaces))
    return filed


@dataclass(slots=True, frozen=True)
class _RegistrationJob:
    session_id: str
    memory_class: str
    note: str
    session_config: dict[str, Any]


class MemoryToolService(AiixUnit):
    """Handle the memory tools and own the background registration queue.

    `session_config_for(session_id, runtime_id)` resolves the calling agent's
    config, which carries its model and the session's `enable_memory` switch.
    """

    def __init__(
        self,
        memory_service: SimpleMemoryService,
        worker: MemoryWorker,
        session_config_for: Callable[[str, str | None], dict[str, Any]],
    ) -> None:
        super().__init__()
        self._memory = memory_service
        self._worker = worker
        self._session_config_for = session_config_for
        self._jobs: queue.Queue[Callable[[], None] | None] = queue.Queue()
        self._thread: threading.Thread | None = None
        self.start()

    def _on_start(self) -> None:
        self._thread = threading.Thread(
            target=self._run_jobs,
            name="aiix-memory-register",
            daemon=True,
        )
        self._thread.start()

    def _on_stop(self) -> None:
        # Pending notes are dropped rather than waited on: each needs a model call,
        # and shutdown must not hang on one.
        while True:
            try:
                self._jobs.get_nowait()
                self._jobs.task_done()
            except queue.Empty:
                break
        self._jobs.put(None)
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None

    def submit(self, job: Callable[[], None]) -> None:
        """Run one memory job on the background worker, after earlier ones."""

        self._jobs.put(job)

    def run_and_wait(self, job: Callable[[], None], timeout: float = 60.0) -> bool:
        """Run `job` on the memory worker, after queued jobs, and wait for it.

        Returns whether it finished within `timeout`. Running it on the worker keeps
        every memory write in one serial order.
        """

        done = threading.Event()

        def wrapped() -> None:
            try:
                job()
            finally:
                done.set()

        self.submit(wrapped)
        return done.wait(timeout)

    def wait_idle(self, timeout: float = 10.0) -> bool:
        """Block until every queued memory job has run, or `timeout` passes."""

        done = threading.Event()

        def wait() -> None:
            self._jobs.join()
            done.set()

        threading.Thread(target=wait, daemon=True).start()
        return done.wait(timeout)

    def build_registry(self) -> ToolRegistry:
        """Return the registry the memory runtime executes tools from."""

        registry = ToolRegistry()
        registry.register(MEMORY_REGISTER_DEFINITION, self.memory_register)
        registry.register(MEMORY_SEARCH_DEFINITION, self.memory_search)
        return registry

    # -- Tool handlers ----------------------------------------------------------

    def memory_register(
        self,
        arguments: dict[str, object],
        context: ToolExecutionContext,
    ) -> ToolResult:
        """Queue one note for filing, after the checks that need no model."""

        memory_class = str(arguments.get("memory_class", "")).strip()
        note = re.sub(r"\s+", " ", str(arguments.get("note", "")).strip())
        failure = self._refusal(
            "memory_register", memory_class, REGISTER_CLASSES, context
        )
        if failure is not None:
            return failure
        if not note:
            return _failed("memory_register", "The note is empty.")
        if len(note) > _MAX_NOTE_CHARS:
            return _failed(
                "memory_register",
                f"The note is longer than {_MAX_NOTE_CHARS} characters; shorten it.",
            )
        if looks_like_secret(note):
            return _failed(
                "memory_register",
                "The note looks like it contains a secret; secrets are never stored.",
            )
        session_id = context.session_id or ""
        if not self._memory.can_write(session_id):
            return _failed(
                "memory_register",
                "Memory is read-only in this session: another session holds the "
                "memory file for writing.",
            )
        job = _RegistrationJob(
            session_id=session_id,
            memory_class=memory_class,
            note=note,
            session_config=self._config(context),
        )
        self.submit(lambda: self._file(job))
        return ToolResult(
            tool_name="memory_register",
            success=True,
            output={
                "memory_class": memory_class,
                "status": "queued",
                "detail": "The note will be filed into memory in the background.",
            },
        )

    def memory_search(
        self,
        arguments: dict[str, object],
        context: ToolExecutionContext,
    ) -> ToolResult:
        """Return the remembered items relevant to one query."""

        memory_class = str(arguments.get("memory_class", "")).strip()
        query = str(arguments.get("query", "")).strip()
        failure = self._refusal("memory_search", memory_class, SEARCH_CLASSES, context)
        if failure is not None:
            return failure
        if not query:
            return _failed("memory_search", "The query is empty.")
        query = query[:_MAX_QUERY_CHARS]
        items = self._memory.list_items(memory_class)
        hits = self._exact(memory_class, query, items)
        if hits is None:
            hits = (
                self._worker.match(self._config(context), memory_class, query, items)
                if items
                else []
            )
        session_id = context.session_id or ""
        for index in hits:
            self._memory.touch(session_id, memory_class, items[index].key())
        output: dict[str, object] = {
            "memory_class": memory_class,
            "matches": [items[index].to_dict() for index in hits],
            "note": HISTORICAL_NOTE if hits else _NOTHING_FOUND[memory_class],
        }
        return ToolResult(tool_name="memory_search", success=True, output=output)

    # -- Internals --------------------------------------------------------------

    def _config(self, context: ToolExecutionContext) -> dict[str, Any]:
        try:
            return dict(
                self._session_config_for(
                    context.session_id or "", context.source_runtime_id
                )
            )
        except Exception:  # noqa: BLE001
            return {}

    def _refusal(
        self,
        tool_name: str,
        memory_class: str,
        allowed: tuple[str, ...],
        context: ToolExecutionContext,
    ) -> ToolResult | None:
        if memory_class not in allowed:
            return _failed(
                tool_name,
                f"Unsupported memory class '{memory_class}'. Use one of: "
                + ", ".join(allowed),
            )
        if not bool(self._config(context).get("enable_memory", True)):
            return _failed(tool_name, "Memory is turned off for this session.")
        if not self._memory.settings.enabled(memory_class):
            return _failed(tool_name, f"The '{memory_class}' memory class is turned off.")
        return None

    @staticmethod
    def _exact(memory_class: str, query: str, items: list[MemoryItem]) -> list[int] | None:
        """Return an exact key hit without a model call, or None to keep looking."""

        if memory_class != TERMS:
            return None
        wanted = query.casefold()
        for index, item in enumerate(items):
            if item.key() == wanted:
                return [index]
        return None

    def _run_jobs(self) -> None:
        while True:
            job = self._jobs.get()
            try:
                if job is None:
                    return
                job()
            except Exception:  # noqa: BLE001 - one bad job never stops the queue
                pass
            finally:
                self._jobs.task_done()

    def _file(self, job: _RegistrationJob) -> None:
        if not self._memory.can_write(job.session_id):
            return
        existing = self._memory.list_items(job.memory_class)
        filed = self._worker.file_note(
            job.session_config, job.memory_class, job.note, existing
        )
        if filed.item is None or looks_like_secret(_item_text(filed.item)):
            return
        self._memory.register(job.session_id, filed.item, replaces=filed.replaces)


_NOTHING_FOUND = {
    EXPERIENCE: "No related experience is remembered.",
    KEY_INFO: "Nothing is remembered about this; ask the user.",
    TERMS: "This term is not remembered; ask the user what it means.",
}


def _failed(tool_name: str, error: str) -> ToolResult:
    return ToolResult(tool_name=tool_name, success=False, error=error)
