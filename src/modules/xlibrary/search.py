"""Lexical candidate search over the library catalog.

The librarian is the semantic layer; this only has to surface good candidates. It
scores case-folded, lightly stemmed tokens over title, path, tags, summary, and
extracted text, with exact and prefix matches, and breaks ties by recency.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Iterable

from .model import Document, path_in_prefix

FIELD_WEIGHTS = {"title": 4.0, "path": 3.0, "tags": 3.0, "summary": 2.0, "text": 1.0}
ARCHIVED_FACTOR = 0.6
PREFIX_FACTOR = 0.5
EXCERPT_CHARS = 300
_TOKEN = re.compile(r"[^\W_]+", re.UNICODE)
_SUFFIXES = ("ing", "ed", "es", "s")


def stem(token: str) -> str:
    for suffix in _SUFFIXES:
        if len(token) > len(suffix) + 3 and token.endswith(suffix):
            return token[: -len(suffix)]
    return token


def tokens(text: str) -> list[str]:
    return [stem(item) for item in _TOKEN.findall(text.casefold())]


@dataclass(slots=True)
class _Entry:
    document: Document
    fields: dict[str, set[str]] = field(default_factory=dict)
    text: str = ""


@dataclass(slots=True)
class SearchFilters:
    kind: str | None = None
    path_prefix: str = "/"
    tags: tuple[str, ...] = ()
    statuses: tuple[str, ...] = ("active", "archived")
    updated_after: str | None = None
    updated_before: str | None = None

    def admits(self, document: Document) -> bool:
        if document.status not in self.statuses:
            return False
        if self.kind and document.kind != self.kind:
            return False
        if not path_in_prefix(document.path, self.path_prefix):
            return False
        if self.tags and not set(self.tags) <= set(document.tags):
            return False
        if self.updated_after and document.updated_at < self.updated_after:
            return False
        if self.updated_before and document.updated_at > self.updated_before:
            return False
        return True


class SearchIndex:
    """An in-memory index of every document, rebuilt at start and updated on write."""

    def __init__(self) -> None:
        self._entries: dict[str, _Entry] = {}

    def clear(self) -> None:
        self._entries.clear()

    def put(self, document: Document, text: str | None) -> None:
        self._entries[document.doc_id] = _Entry(
            document=document,
            fields={
                "title": set(tokens(document.title)),
                "path": set(tokens(document.path.replace("-", " "))),
                "tags": set(tokens(" ".join(document.tags))),
                "summary": set(tokens(document.summary)),
                "text": set(tokens(text or "")),
            },
            text=text or "",
        )

    def drop(self, doc_id: str) -> None:
        self._entries.pop(doc_id, None)

    def documents(self) -> Iterable[Document]:
        return (entry.document for entry in self._entries.values())

    def admitted(self, filters: SearchFilters) -> list[Document]:
        return [entry.document for entry in self._entries.values() if filters.admits(entry.document)]

    def text_of(self, doc_id: str) -> str:
        entry = self._entries.get(doc_id)
        return entry.text if entry is not None else ""

    def rank(self, query: str, filters: SearchFilters) -> list[tuple[str, float]]:
        """Return `(doc_id, lexical score)` for every admitted match, best first."""

        query_tokens = list(dict.fromkeys(tokens(query)))
        scored: list[tuple[float, str, str]] = []
        for entry in self._entries.values():
            document = entry.document
            if not filters.admits(document):
                continue
            score = self._score(entry, query_tokens) if query_tokens else 1.0
            if score <= 0:
                continue
            if document.status == "archived":
                score *= ARCHIVED_FACTOR
            scored.append((score, document.updated_at, document.doc_id))
        scored.sort(key=lambda item: (item[0], item[1]), reverse=True)
        return [(doc_id, score) for score, _updated, doc_id in scored]

    def hit(self, doc_id: str, query: str, score: float) -> dict[str, object]:
        """Shape one result: metadata, summary, score, and an excerpt when allowed."""

        entry = self._entries[doc_id]
        hit = entry.document.summary_dict()
        hit["score"] = round(score, 4)
        hit["summary"] = entry.document.summary
        if entry.document.sensitivity != "confidential":
            excerpt = _excerpt(entry.text, list(dict.fromkeys(tokens(query))))
            if excerpt:
                hit["excerpt"] = excerpt
        return hit

    def search(
        self,
        query: str,
        filters: SearchFilters,
        limit: int,
    ) -> list[dict[str, object]]:
        ranked = self.rank(query, filters)[: max(1, limit)]
        return [self.hit(doc_id, query, score) for doc_id, score in ranked]

    @staticmethod
    def _score(entry: _Entry, query_tokens: list[str]) -> float:
        score = 0.0
        for token in query_tokens:
            for name, weight in FIELD_WEIGHTS.items():
                values = entry.fields.get(name, set())
                if token in values:
                    score += weight
                elif len(token) >= 3 and any(value.startswith(token) for value in values):
                    score += weight * PREFIX_FACTOR
        return score


def _excerpt(text: str, query_tokens: list[str]) -> str:
    if not text:
        return ""
    folded = text.casefold()
    position = -1
    for token in query_tokens:
        found = folded.find(token)
        if found >= 0 and (position < 0 or found < position):
            position = found
    if position < 0:
        return ""
    start = max(0, position - EXCERPT_CHARS // 3)
    snippet = " ".join(text[start : start + EXCERPT_CHARS].split())
    return ("..." if start else "") + snippet + ("..." if start + EXCERPT_CHARS < len(text) else "")
