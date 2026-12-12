"""Session-independent memory: classes, each a fixed-size most-recent-first queue.

Every class is an ordered list whose first item is the most recently registered or
recalled. Registering an item whose key already exists replaces it and moves it to
the top; registering a new item inserts it at the top and drops the tail once the
class is full. Recalling an item moves it to the top. There is no pinning: the
window is strictly sliding.

Items hold only what recall needs. A `ref` is a lookup pointer into the session that
produced the item, never ownership.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, ClassVar, Union

CONVERSATION = "conversation"
SYSTEM = "system"
EXPERIENCE = "experience"
KEY_INFO = "key_info"
TERMS = "terms"
BEHAVIOR = "behavior"

MEMORY_CLASSES: tuple[str, ...] = (CONVERSATION, EXPERIENCE, KEY_INFO, TERMS, BEHAVIOR, SYSTEM)


def _required(payload: dict[str, Any], name: str) -> str:
    value = str(payload.get(name, "")).strip()
    if not value:
        raise ValueError(f"Memory field '{name}' must not be empty.")
    return value


def _optional(payload: dict[str, Any], name: str) -> str:
    return str(payload.get(name, "") or "").strip()


def _compact(fields: dict[str, str]) -> dict[str, str]:
    """Drop empty optional fields so stored items stay minimal."""

    return {name: value for name, value in fields.items() if value}


@dataclass(slots=True, frozen=True)
class ConversationMemory:
    """Abstract of one earlier conversation topic and where to recall it from."""

    memory_class: ClassVar[str] = CONVERSATION

    title: str
    abstract: str
    ref: str

    def key(self) -> str:
        return self.ref

    def to_dict(self) -> dict[str, str]:
        return {"title": self.title, "abstract": self.abstract, "ref": self.ref}

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "ConversationMemory":
        return cls(
            title=_optional(payload, "title"),
            abstract=_required(payload, "abstract"),
            ref=_required(payload, "ref"),
        )


@dataclass(slots=True, frozen=True)
class ExperienceMemory:
    """One lesson the agent learned: a worked task, or a diagnosed failure."""

    memory_class: ClassVar[str] = EXPERIENCE

    situation: str
    lesson: str

    def key(self) -> str:
        return self.situation.casefold()

    def to_dict(self) -> dict[str, str]:
        return {"situation": self.situation, "lesson": self.lesson}

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "ExperienceMemory":
        return cls(
            situation=_required(payload, "situation"),
            lesson=_required(payload, "lesson"),
        )


@dataclass(slots=True, frozen=True)
class SystemMemory(ExperienceMemory):
    """A lesson restricted to one execution environment."""

    memory_class: ClassVar[str] = SYSTEM
    scope: tuple[tuple[str, str], ...]

    def key(self) -> str:
        return repr(self.scope) + ":" + self.situation.casefold()

    @classmethod
    def from_dict(cls, payload):
        scope = payload.get("scope")
        if not isinstance(scope, dict) or not scope.get("host") or not scope.get("shell"):
            raise ValueError("Missing system scope")
        return cls(_required(payload, "situation"), _required(payload, "lesson"),
                   tuple(sorted((str(k), str(v)) for k, v in scope.items())))


@dataclass(slots=True, frozen=True)
class KeyInfoMemory:
    """A decision, instruction, or personal detail the user gave the agent."""

    memory_class: ClassVar[str] = KEY_INFO

    text: str
    when: str = ""

    def key(self) -> str:
        return self.text.casefold()

    def to_dict(self) -> dict[str, str]:
        return _compact({"text": self.text, "when": self.when})

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "KeyInfoMemory":
        return cls(text=_required(payload, "text"), when=_optional(payload, "when"))


@dataclass(slots=True, frozen=True)
class TermMemory:
    """What a word, jargon term, or acronym means to this user."""

    memory_class: ClassVar[str] = TERMS

    term: str
    means: str
    ref: str = ""

    def key(self) -> str:
        return self.term.casefold()

    def to_dict(self) -> dict[str, str]:
        return _compact({"term": self.term, "means": self.means, "ref": self.ref})

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "TermMemory":
        return cls(
            term=_required(payload, "term"),
            means=_required(payload, "means"),
            ref=_optional(payload, "ref"),
        )


@dataclass(slots=True, frozen=True)
class BehaviorMemory:
    """A user preference about how the agent should behave."""

    memory_class: ClassVar[str] = BEHAVIOR

    text: str

    def key(self) -> str:
        return self.text.casefold()

    def to_dict(self) -> dict[str, str]:
        return {"text": self.text}

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "BehaviorMemory":
        return cls(text=_required(payload, "text"))


MemoryItem = Union[
    ConversationMemory, SystemMemory, ExperienceMemory, KeyInfoMemory, TermMemory, BehaviorMemory
]

ITEM_TYPES: dict[str, type] = {
    CONVERSATION: ConversationMemory,
    EXPERIENCE: ExperienceMemory,
    SYSTEM: SystemMemory,
    KEY_INFO: KeyInfoMemory,
    TERMS: TermMemory,
    BEHAVIOR: BehaviorMemory,
}


def parse_memory_item(memory_class: str, payload: dict[str, Any]) -> MemoryItem:
    """Build one item of `memory_class` from stored or tool-supplied fields."""

    item_type = ITEM_TYPES.get(memory_class)
    if item_type is None:
        raise ValueError(f"Unknown memory class: {memory_class}")
    return item_type.from_dict(payload)


@dataclass(slots=True)
class MemoryQueues:
    """Hold the most-recent-first queues of one memory file."""

    queues: dict[str, list[MemoryItem]] = field(
        default_factory=lambda: {name: [] for name in MEMORY_CLASSES}
    )

    # Derived search data is stored with each item but never rendered as content.
    indexes: dict[tuple[str, str], dict[str, Any]] = field(default_factory=dict)

    def stored(self, item: MemoryItem) -> dict[str, Any]:
        result = dict(item.to_dict())
        if isinstance(item, SystemMemory):
            result["scope"] = dict(item.scope)
        index = self.indexes.get((item.memory_class, item.key()))
        if index:
            result["index"] = index
        return result

    def items(self, memory_class: str) -> list[MemoryItem]:
        """Return one class's queue, most recent first."""

        return list(self.queues.get(memory_class, []))

    def register(self, item: MemoryItem, capacity: int) -> bool:
        """Insert or refresh `item` at the top; return whether the queue changed.

        An item with the same key is replaced, which is how an update lands. A new
        item past `capacity` pushes the oldest one out.
        """

        queue = self.queues.setdefault(item.memory_class, [])
        key = item.key()
        existing = [index for index, old in enumerate(queue) if old.key() == key]
        if existing and existing[0] == 0 and queue[0] == item:
            return False
        for index in reversed(existing):
            del queue[index]
        self.indexes.pop((item.memory_class, key), None)
        queue.insert(0, item)
        for removed in queue[max(capacity, 0):]:
            self.indexes.pop((removed.memory_class, removed.key()), None)
        del queue[max(capacity, 0):]
        return True

    def remove(self, memory_class: str, key: str) -> bool:
        """Drop the item with `key`; return whether one was removed."""

        queue = self.queues.get(memory_class, [])
        for index, item in enumerate(queue):
            if item.key() == key:
                del queue[index]
                self.indexes.pop((memory_class, key), None)
                return True
        return False

    def touch(self, memory_class: str, key: str) -> bool:
        """Move the item with `key` to the top after a recall."""

        queue = self.queues.get(memory_class, [])
        for index, item in enumerate(queue):
            if item.key() == key:
                if index:
                    queue.insert(0, queue.pop(index))
                return index > 0
        return False

    def to_dict(self) -> dict[str, list[dict[str, str]]]:
        """Return the file form; empty classes are omitted."""

        return {
            name: [self.stored(item) for item in self.queues[name]]
            for name in MEMORY_CLASSES
            if self.queues.get(name)
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "MemoryQueues":
        """Load every valid item; malformed items and unknown classes are skipped."""

        loaded = cls()
        for name in MEMORY_CLASSES:
            raw_items = payload.get(name, [])
            if not isinstance(raw_items, list):
                continue
            seen: set[str] = set()
            for raw in raw_items:
                if not isinstance(raw, dict):
                    continue
                try:
                    item = parse_memory_item(name, raw)
                except ValueError:
                    continue
                if item.key() in seen:
                    continue
                seen.add(item.key())
                loaded.queues[name].append(item)
                if isinstance(raw.get("index"), dict):
                    loaded.indexes[name, item.key()] = raw["index"]
        return loaded
