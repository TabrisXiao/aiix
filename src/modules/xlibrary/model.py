"""Document records and validation for the xlibrary store.

A document's `meta.json` is the authority for everything the library knows about
it; these dataclasses are its in-memory shape. Physical files are keyed by
`doc_id`; the user-facing location is the logical `path`.
"""

from __future__ import annotations

import base64
import re
import secrets
from dataclasses import dataclass, field
from typing import Any

SCHEMA_VERSION = 1

STATUSES = ("active", "archived", "trashed")
SENSITIVITIES = ("normal", "personal", "confidential")
RELATION_TYPES = ("derived_from", "supersedes", "attachment_of", "same_as")
SOURCE_KINDS = ("user_file", "agent_written", "imported_from_doc", "integrity_adopt")
INTEGRITY_FLAGS = ("modified", "missing")

MAX_TITLE_CHARS = 200
MAX_SUMMARY_CHARS = 600
MAX_TAGS = 20
MAX_TAG_CHARS = 40
MAX_KIND_CHARS = 40
MAX_NOTE_CHARS = 400

_DOC_ID = re.compile(r"^doc_[a-z2-7]{12}$")
_SEGMENT = re.compile(r"^[a-z0-9][a-z0-9._-]*$")
_SLUG = re.compile(r"^[a-z0-9][a-z0-9_-]*$")


class LibraryError(ValueError):
    """Report a library request that cannot be carried out, with a model-readable reason."""


def new_doc_id() -> str:
    """Return a random, stable document identifier: `doc_` + 12 base32 characters."""

    raw = base64.b32encode(secrets.token_bytes(10)).decode("ascii").lower()
    return "doc_" + raw[:12]


def require_doc_id(value: object) -> str:
    text = str(value or "").strip()
    if not _DOC_ID.match(text):
        raise LibraryError(f"'{text}' is not a document id (doc_ followed by 12 characters).")
    return text


def normalize_path(value: object) -> str:
    """Normalize a logical path such as `/Career/Resumes/Acme 2026`.

    Segments are lowercased and spaces become `-`; each segment then uses only
    letters, digits, `.`, `_`, and `-`. The result starts with `/` and has no
    trailing `/`. The root `/` itself is not a document path.
    """

    text = str(value or "").strip().replace("\\", "/")
    segments = [segment.strip() for segment in text.split("/") if segment.strip()]
    if not segments:
        raise LibraryError("A document path needs at least one segment, such as /work/notes.")
    normalized = []
    for segment in segments:
        cleaned = re.sub(r"\s+", "-", segment.lower())
        if cleaned in {".", ".."} or not _SEGMENT.match(cleaned):
            raise LibraryError(
                f"Path segment '{segment}' may contain only letters, digits, '.', '_', and '-'."
            )
        normalized.append(cleaned)
    return "/" + "/".join(normalized)


def normalize_prefix(value: object) -> str:
    """Normalize a path prefix; `/` (or empty) means the whole library."""

    text = str(value or "").strip()
    if text in {"", "/"}:
        return "/"
    return normalize_path(text)


def path_in_prefix(path: str, prefix: str) -> bool:
    return prefix == "/" or path == prefix or path.startswith(prefix + "/")


def normalize_title(value: object) -> str:
    text = " ".join(str(value or "").split())
    if not text:
        raise LibraryError("A document needs a title.")
    if len(text) > MAX_TITLE_CHARS:
        raise LibraryError(f"A title may have at most {MAX_TITLE_CHARS} characters.")
    return text


def normalize_kind(value: object) -> str:
    text = re.sub(r"\s+", "_", str(value or "").strip().lower())
    if not text:
        raise LibraryError("A document needs a kind, such as resume, contract, or report.")
    if len(text) > MAX_KIND_CHARS or not _SLUG.match(text):
        raise LibraryError(
            f"Kind '{value}' must be one word of letters, digits, '_' or '-' "
            f"(at most {MAX_KIND_CHARS} characters)."
        )
    return text


def normalize_tags(value: object) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, (list, tuple)):
        raise LibraryError("Tags must be a list of strings.")
    tags: list[str] = []
    for item in value:
        tag = re.sub(r"\s+", "-", str(item).strip().lower())
        if not tag:
            continue
        if len(tag) > MAX_TAG_CHARS or not _SLUG.match(tag):
            raise LibraryError(f"Tag '{item}' may contain only letters, digits, '_', and '-'.")
        if tag not in tags:
            tags.append(tag)
    if len(tags) > MAX_TAGS:
        raise LibraryError(f"A document may have at most {MAX_TAGS} tags.")
    return tags


def normalize_summary(value: object) -> str:
    text = " ".join(str(value or "").split())
    if not text:
        raise LibraryError("A document needs a factual summary written from its content.")
    if len(text) > MAX_SUMMARY_CHARS:
        raise LibraryError(f"A summary may have at most {MAX_SUMMARY_CHARS} characters.")
    return text


def normalize_choice(value: object, choices: tuple[str, ...], label: str) -> str:
    text = str(value or "").strip().lower()
    if text not in choices:
        raise LibraryError(f"{label} must be one of: {', '.join(choices)}.")
    return text


def normalize_note(value: object) -> str:
    text = " ".join(str(value or "").split())
    return text[:MAX_NOTE_CHARS]


@dataclass(slots=True)
class Relation:
    type: str
    doc_id: str

    def to_dict(self) -> dict[str, str]:
        return {"type": self.type, "doc_id": self.doc_id}

    @classmethod
    def parse(cls, payload: object) -> "Relation":
        if not isinstance(payload, dict):
            raise LibraryError("Each relation must be an object with type and doc_id.")
        return cls(
            type=normalize_choice(payload.get("type"), RELATION_TYPES, "Relation type"),
            doc_id=require_doc_id(payload.get("doc_id")),
        )


@dataclass(slots=True)
class StoredFile:
    """One payload file inside a document folder: a version or a rendition."""

    file: str
    media_type: str
    sha256: str
    bytes: int
    added_at: str
    text: str | None = None
    integrity: str | None = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "file": self.file,
            "media_type": self.media_type,
            "sha256": self.sha256,
            "bytes": self.bytes,
            "added_at": self.added_at,
        }
        if self.text:
            payload["text"] = self.text
        if self.integrity:
            payload["integrity"] = self.integrity
        return payload

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "StoredFile":
        integrity = payload.get("integrity")
        return cls(
            file=str(payload["file"]),
            media_type=str(payload.get("media_type") or "application/octet-stream"),
            sha256=str(payload["sha256"]),
            bytes=int(payload["bytes"]),
            added_at=str(payload["added_at"]),
            text=str(payload["text"]) if payload.get("text") else None,
            integrity=str(integrity) if integrity in INTEGRITY_FLAGS else None,
        )


@dataclass(slots=True)
class Version(StoredFile):
    version: int = 0
    source: dict[str, str] = field(default_factory=dict)
    renditions: list[StoredFile] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        payload = {"version": self.version, **StoredFile.to_dict(self)}
        payload["source"] = dict(self.source)
        if self.renditions:
            payload["renditions"] = [item.to_dict() for item in self.renditions]
        return payload

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "Version":
        base = StoredFile.from_dict(payload)
        raw_source = payload.get("source")
        return cls(
            file=base.file,
            media_type=base.media_type,
            sha256=base.sha256,
            bytes=base.bytes,
            added_at=base.added_at,
            text=base.text,
            integrity=base.integrity,
            version=int(payload["version"]),
            source={
                str(key): str(value)
                for key, value in (raw_source.items() if isinstance(raw_source, dict) else ())
            },
            renditions=[
                StoredFile.from_dict(item)
                for item in payload.get("renditions", []) or []
                if isinstance(item, dict)
            ],
        )

    def stored_files(self) -> list[StoredFile]:
        return [self, *self.renditions]


@dataclass(slots=True)
class Document:
    doc_id: str
    title: str
    path: str
    kind: str
    summary: str
    created_at: str
    updated_at: str
    tags: list[str] = field(default_factory=list)
    status: str = "active"
    sensitivity: str = "normal"
    relations: list[Relation] = field(default_factory=list)
    versions: list[Version] = field(default_factory=list)
    current_version: int = 0
    last_accessed_at: str | None = None
    trashed_at: str | None = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "schema": SCHEMA_VERSION,
            "doc_id": self.doc_id,
            "title": self.title,
            "path": self.path,
            "kind": self.kind,
            "tags": list(self.tags),
            "summary": self.summary,
            "status": self.status,
            "sensitivity": self.sensitivity,
            "relations": [item.to_dict() for item in self.relations],
            "current_version": self.current_version,
            "versions": [item.to_dict() for item in self.versions],
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }
        if self.last_accessed_at:
            payload["last_accessed_at"] = self.last_accessed_at
        if self.trashed_at:
            payload["trashed_at"] = self.trashed_at
        return payload

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "Document":
        if int(payload.get("schema", 0)) != SCHEMA_VERSION:
            raise LibraryError("Unsupported document schema version.")
        status = str(payload.get("status") or "active")
        sensitivity = str(payload.get("sensitivity") or "normal")
        return cls(
            doc_id=require_doc_id(payload.get("doc_id")),
            title=str(payload["title"]),
            path=str(payload["path"]),
            kind=str(payload["kind"]),
            tags=[str(item) for item in payload.get("tags", []) or []],
            summary=str(payload.get("summary") or ""),
            status=status if status in STATUSES else "active",
            sensitivity=sensitivity if sensitivity in SENSITIVITIES else "normal",
            relations=[
                Relation(type=str(item["type"]), doc_id=str(item["doc_id"]))
                for item in payload.get("relations", []) or []
                if isinstance(item, dict) and item.get("type") in RELATION_TYPES
            ],
            versions=[
                Version.from_dict(item)
                for item in payload.get("versions", []) or []
                if isinstance(item, dict)
            ],
            current_version=int(payload.get("current_version") or 0),
            created_at=str(payload["created_at"]),
            updated_at=str(payload["updated_at"]),
            last_accessed_at=(
                str(payload["last_accessed_at"]) if payload.get("last_accessed_at") else None
            ),
            trashed_at=str(payload["trashed_at"]) if payload.get("trashed_at") else None,
        )

    def version(self, number: int | None = None) -> Version:
        wanted = self.current_version if number is None else int(number)
        for item in self.versions:
            if item.version == wanted:
                return item
        raise LibraryError(f"Document {self.doc_id} has no version {wanted}.")

    def summary_dict(self) -> dict[str, Any]:
        """The compact view used in search hits, trees, and tool results."""

        current = self.version() if self.versions else None
        payload: dict[str, Any] = {
            "doc_id": self.doc_id,
            "title": self.title,
            "path": self.path,
            "kind": self.kind,
            "tags": list(self.tags),
            "status": self.status,
            "sensitivity": self.sensitivity,
            "current_version": self.current_version,
            "updated_at": self.updated_at,
        }
        if current is not None:
            payload["media_type"] = current.media_type
            payload["renditions"] = [item.media_type for item in current.renditions]
        flagged = [
            {"version": version.version, "file": item.file, "integrity": item.integrity}
            for version in self.versions
            for item in version.stored_files()
            if item.integrity
        ]
        if flagged:
            payload["integrity_flags"] = flagged
        return payload
