"""One deterministic ranker for filing, explicit lookup and automatic recall."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterable

from modules.memory.records import MemoryItem, MemoryQueues

_WORD = re.compile(r"[a-z0-9]+|[\u3040-\u30ff\u3400-\u9fff\uac00-\ud7af]+|[^\W_]+")
_STOP = frozenset("the and this what that when with our your you for use how have does from are".split())


def identifier(item: MemoryItem) -> str:
    key = item.memory_class + "\0" + item.key()
    return item.memory_class[0] + ":" + hashlib.sha256(key.encode()).hexdigest()[:12]


def _stem(word: str) -> str:
    if word.isascii() and len(word) > 3:
        if len(word) > 4:
            word = re.sub(r"(ing|ed|s)$", "", word)
        if len(word) > 3:
            word = word.removesuffix("e")
    return word


def _grams(word: str, size: int) -> set[str]:
    return {word[i:i + size] for i in range(len(word) - size + 1)}


def _tokens(text: str) -> frozenset[str]:
    result = set()
    for word in _WORD.findall(text.casefold()):
        if word in _STOP or len(word) < 2:
            continue
        result.add(_stem(word))
        if not word.isascii():
            result.update(_grams(word, 2))
            result.update(_grams(word, 3))
    return frozenset(result)


def _similarity(query, words):
    if not query or not words:
        return 0.0
    hits = len(query & words)
    if not hits:
        # Only long words have enough fragments for typo tolerance.
        for token in query:
            if len(token) < 5:
                continue
            grams = _grams(token, 3)
            if any(len(grams & _grams(other, 3)) >= max(2, len(grams) * .45)
                   for other in words):
                hits += .7
    return hits / min(2, len(query))


def rank(query: str, items: Iterable[MemoryItem], queues: MemoryQueues,
         threshold: float = .32) -> list[MemoryItem]:
    """Stable sort keeps the queue order for equal scores."""
    query = query.strip().casefold()
    if re.fullmatch(r"[a-z]:[0-9a-f]{12}", query):
        query = "id:" + query
    if query.startswith("id:"):
        return [item for item in items if identifier(item) == query[3:].strip()]
    words = _tokens(query[:2000])
    ranked = []
    for item in items:
        if item.key() == query:
            score = 100
        else:
            fields = queues.indexes.get((item.memory_class, item.key()), {})
            body = " ".join(item.to_dict().values())
            score = max(
                _similarity(words, _tokens(body)),
                1.5 * _similarity(words, _tokens(str(fields.get("keywords", "")))),
                1.6 * _similarity(words, _tokens(str(fields.get("aliases", "")))),
                .9 * _similarity(words, _tokens(str(fields.get("paraphrase", "")))),
            )
        if score >= threshold and score > 0:
            ranked.append((score, item))
    return [item for _, item in sorted(ranked, key=lambda pair: -pair[0])]


def render(items, heading: str, budget: int) -> str:
    lines = [heading]
    size = len(heading)
    for item in items:
        line = f"- [{identifier(item)}] " + " — ".join(item.to_dict().values())
        if size + 1 + len(line) <= budget:
            lines.append(line)
            size += 1 + len(line)
    return "\n".join(lines) if len(lines) > 1 else ""
