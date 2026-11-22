"""Optional semantic search: a pluggable embedder and the library's vector cache.

xlibrary ships no embedding provider. A provider is an installed Python package
that registers a factory under the `aiix.xlibrary.embedders` entry-point group;
`embedding.provider` names it, and `embedding.options` is passed to the factory.
The factory returns an `Embedder`: an object with a stable `model_id` and an
`embed(texts) -> vectors` method. Tests and embedding hosts can also attach one
directly with `LibraryStore.set_embedder`.

Vectors are a derived cache (`vectors.json` in the library root), one per
document, keyed by the hash of the text that was embedded, so a changed title,
summary, or current version is re-embedded. They are computed lazily, at search
time, at most `max_per_search` documents per search, and are dropped wholesale
when the model changes. Confidential documents are not sent to the embedder
unless `include_confidential` is true. Any embedder failure leaves search lexical
and is reported, never raised.
"""

from __future__ import annotations

import hashlib
import math
from dataclasses import dataclass
from importlib import metadata
from typing import Any, Protocol, Sequence

ENTRY_POINT_GROUP = "aiix.xlibrary.embedders"


class Embedder(Protocol):
    model_id: str

    def embed(self, texts: Sequence[str]) -> Sequence[Sequence[float]]: ...


@dataclass(frozen=True)
class EmbeddingSettings:
    provider: str = ""
    options: dict[str, Any] | None = None
    batch_size: int = 32
    max_per_search: int = 256
    input_chars: int = 2000
    min_similarity: float = 0.25
    include_confidential: bool = False

    @classmethod
    def from_dict(cls, raw: object) -> "EmbeddingSettings":
        if raw is None:
            return cls()
        if not isinstance(raw, dict):
            raise ValueError("xlibrary embedding settings must be an object.")
        options = raw.get("options")
        options = {} if options is None else options
        if not isinstance(options, dict):
            raise ValueError("xlibrary embedding.options must be an object.")
        include = raw.get("include_confidential", False)
        if not isinstance(include, bool):
            raise ValueError("xlibrary embedding.include_confidential must be a boolean.")
        values = {}
        for name, default in (("batch_size", 32), ("max_per_search", 256), ("input_chars", 2000)):
            try:
                values[name] = int(raw.get(name, default))
            except (TypeError, ValueError) as exc:
                raise ValueError(f"xlibrary embedding.{name} must be an integer.") from exc
            if values[name] < 1:
                raise ValueError(f"xlibrary embedding.{name} must be at least 1.")
        try:
            similarity = float(raw.get("min_similarity", 0.25))
        except (TypeError, ValueError) as exc:
            raise ValueError("xlibrary embedding.min_similarity must be a number.") from exc
        if not -1.0 <= similarity <= 1.0:
            raise ValueError("xlibrary embedding.min_similarity must be between -1 and 1.")
        return cls(
            provider=str(raw.get("provider") or "").strip(),
            options=dict(options),
            min_similarity=similarity,
            include_confidential=include,
            **values,
        )


def load_embedder(settings: EmbeddingSettings) -> Embedder | None:
    """Build the configured provider's embedder; None when none is configured."""

    if not settings.provider:
        return None
    matches = [
        item
        for item in metadata.entry_points(group=ENTRY_POINT_GROUP)
        if item.name == settings.provider
    ]
    if not matches:
        raise ValueError(
            f"No xlibrary embedding provider '{settings.provider}' is installed "
            f"(entry-point group {ENTRY_POINT_GROUP})."
        )
    factory = matches[0].load()
    embedder = factory(dict(settings.options or {}))
    check_embedder(embedder)
    return embedder


def check_embedder(embedder: object) -> None:
    if not str(getattr(embedder, "model_id", "") or "").strip():
        raise ValueError("An xlibrary embedder needs a non-empty model_id.")
    if not callable(getattr(embedder, "embed", None)):
        raise ValueError("An xlibrary embedder needs an embed(texts) method.")


def input_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:24]


def normalize(vector: Sequence[float]) -> list[float]:
    values = [float(item) for item in vector]
    if not values or any(math.isnan(item) or math.isinf(item) for item in values):
        raise ValueError("The embedder returned an empty or non-finite vector.")
    length = math.sqrt(sum(item * item for item in values))
    if length == 0:
        raise ValueError("The embedder returned a zero vector.")
    return [item / length for item in values]


def cosine(left: Sequence[float], right: Sequence[float]) -> float:
    """Cosine of two unit vectors (their dot product)."""

    return sum(a * b for a, b in zip(left, right))


def fuse(rankings: Sequence[Sequence[str]], k: int = 60) -> dict[str, float]:
    """Reciprocal-rank fusion of ranked doc_id lists."""

    scores: dict[str, float] = {}
    for ranking in rankings:
        for rank, doc_id in enumerate(ranking):
            scores[doc_id] = scores.get(doc_id, 0.0) + 1.0 / (k + rank + 1)
    return scores
