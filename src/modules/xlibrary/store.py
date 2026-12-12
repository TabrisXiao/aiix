"""Durable xlibrary store: layout, write lease, atomic publish, recovery, and verify.

Layout under the library root:

    library.json            schema, library_id, created_at
    library.lock            {"pid", "session_id"} cross-process write lease
    catalog.json            derived index of every document's meta; rebuildable
    docs/<doc_id>/          meta.json, v<N><ext>, v<N>.text.txt, renditions
    trash/<doc_id>/         soft-deleted documents, moved whole
    trash/orphans/          files and folders no meta.json lists, moved at start
    staging/<key>/          in-flight imports; cleared at start
    vectors.json            derived embedding cache (only with an embedder)

`meta.json` is the authority. It is written last (temp file, then rename), after
the payload files it lists are in place, so a crash leaves at worst an orphan that
the next start moves aside.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import threading
import time
import zipfile
from pathlib import Path
from typing import Any, Iterable
from uuid import uuid4

from aiix.domain.protocol import utc_now_iso

from .embedding import (
    EmbeddingSettings,
    check_embedder,
    cosine,
    fuse,
    input_hash,
    load_embedder,
    normalize,
)
from .extract import OcrSettings, extract_text, media_type_for
from .model import (
    SCHEMA_VERSION,
    SENSITIVITIES,
    SOURCE_KINDS,
    STATUSES,
    Document,
    LibraryError,
    Relation,
    StoredFile,
    Version,
    new_doc_id,
    normalize_choice,
    normalize_kind,
    normalize_note,
    normalize_path,
    normalize_prefix,
    normalize_summary,
    normalize_tags,
    normalize_title,
    path_in_prefix,
    require_doc_id,
)
from .search import SearchFilters, SearchIndex

DEFAULT_MAX_FILE_BYTES = 50 * 1024 * 1024
DEFAULT_MAX_IMPORT_FILES = 50
DEFAULT_EXTRACT_MAX_CHARS = 400_000
DEFAULT_EXTRACT_TIMEOUT_SECONDS = 30
DEFAULT_EXPORT_DIR = "xlibrary_exports"
DEFAULT_BUNDLE_MAX_FILES = 500
DEFAULT_READ_LIMIT = 8_000
MAX_READ_LIMIT = 40_000
_HASH_CHUNK = 1024 * 1024
_SUFFIX = re.compile(r"^\.[a-z0-9][a-z0-9_-]{0,15}$")


class LibraryStore:
    """Own the one library of a workspace and serialize every mutation."""

    def __init__(self, data_dir: Path, settings: dict[str, Any] | None = None) -> None:
        settings = dict(settings or {})
        self.data_dir = Path(data_dir).resolve()
        root_setting = str(settings.get("root") or "").strip()
        self.root = (
            Path(root_setting).expanduser().resolve() if root_setting else self.data_dir
        )
        # Desks always live in the module's own data directory (§6.4), even when the
        # library itself is somewhere else.
        self.desk_root = self.data_dir / "desk"
        self.max_file_bytes = _positive_int(
            settings.get("max_file_bytes", DEFAULT_MAX_FILE_BYTES), "max_file_bytes"
        )
        self.max_import_files = _positive_int(
            settings.get("max_import_files", DEFAULT_MAX_IMPORT_FILES), "max_import_files"
        )
        self.extract_max_chars = _positive_int(
            settings.get("extract_max_chars", DEFAULT_EXTRACT_MAX_CHARS),
            "extract_max_chars",
        )
        self.extract_timeout_seconds = _positive_int(
            settings.get("extract_timeout_seconds", DEFAULT_EXTRACT_TIMEOUT_SECONDS),
            "extract_timeout_seconds",
        )
        self.bundle_max_files = _positive_int(
            settings.get("bundle_max_files", DEFAULT_BUNDLE_MAX_FILES), "bundle_max_files"
        )
        try:
            self.ocr = OcrSettings.from_dict(settings.get("ocr"))
            self.embedding = EmbeddingSettings.from_dict(settings.get("embedding"))
        except ValueError as exc:
            raise LibraryError(str(exc)) from exc
        export_dir = str(settings.get("export_dir", DEFAULT_EXPORT_DIR)).strip()
        if not export_dir or Path(export_dir).is_absolute() or ".." in Path(export_dir).parts:
            raise LibraryError("xlibrary export_dir must be a relative folder name.")
        self.export_dir = export_dir
        self.library_id = ""
        self._lock = threading.RLock()
        self._documents: dict[str, Document] = {}
        self._hashes: dict[str, tuple[str, int, str]] = {}
        self._index = SearchIndex()
        self._started = False
        self._last_error = ""
        self._embedder: Any = None
        self._embedder_error = ""
        # doc_id -> (hash of the embedded input, unit vector), for `_embedder` only.
        self._vectors: dict[str, tuple[str, list[float]]] = {}
        # (mtime_ns, size) of the catalog this process last wrote or loaded; a
        # different stamp means another process changed the library (§20).
        self._catalog_stamp: tuple[int, int] | None = None
        self._recover = True

    # -- layout ---------------------------------------------------------------

    @property
    def docs_dir(self) -> Path:
        return self.root / "docs"

    @property
    def trash_dir(self) -> Path:
        return self.root / "trash"

    @property
    def staging_dir(self) -> Path:
        return self.root / "staging"

    @property
    def catalog_path(self) -> Path:
        return self.root / "catalog.json"

    @property
    def manifest_path(self) -> Path:
        return self.root / "library.json"

    @property
    def lock_path(self) -> Path:
        return self.root / "library.lock"

    @property
    def vectors_path(self) -> Path:
        return self.root / "vectors.json"

    def _folder(self, document: Document) -> Path:
        base = self.trash_dir if document.status == "trashed" else self.docs_dir
        return base / document.doc_id

    # -- lifecycle ------------------------------------------------------------

    def start(self, *, recover: bool = True) -> None:
        """Create the layout, clear staging, recover orphans, and build the index.

        `recover=False` opens the library beside a possibly running AIIX process (the
        archive command line): staging, orphans, and the catalog are left alone, so
        another process's in-flight import is never swept.
        """

        with self._lock:
            if self._started:
                return
            self._last_error = ""
            self._recover = recover
            try:
                for directory in (self.docs_dir, self.trash_dir, self.staging_dir):
                    directory.mkdir(parents=True, exist_ok=True)
                self._load_manifest()
                if recover:
                    for leftover in self.staging_dir.iterdir():
                        _remove(leftover)
                self._load_documents()
                self._rebuild_derived(save=recover)
            except Exception as exc:  # noqa: BLE001
                self._last_error = str(exc)
                raise
            self._started = True
            if self._embedder is None and self.embedding.provider:
                try:
                    self._embedder = load_embedder(self.embedding)
                except Exception as exc:  # noqa: BLE001 - search stays lexical
                    self._embedder_error = f"{type(exc).__name__}: {exc}"
            self._load_vectors()

    def stop(self) -> None:
        with self._lock:
            self._started = False
            self.release_lease()

    def last_error(self) -> str | None:
        return self._last_error or None

    def _load_manifest(self) -> None:
        payload = _read_json(self.manifest_path)
        if isinstance(payload, dict) and payload.get("library_id"):
            self.library_id = str(payload["library_id"])
            return
        self.library_id = "lib_" + uuid4().hex[:12]
        _write_json(
            self.manifest_path,
            {
                "schema": SCHEMA_VERSION,
                "library_id": self.library_id,
                "created_at": utc_now_iso(),
            },
        )

    def _load_documents(self) -> None:
        self._documents.clear()
        for base in (self.docs_dir, self.trash_dir):
            for folder in sorted(base.iterdir()):
                if folder.is_dir() and folder.name != "orphans":
                    self._load_folder(folder)

    def _load_folder(self, folder: Path) -> None:
        payload = _read_json(folder / "meta.json")
        if payload is None:
            # A new document whose meta never landed, or a folder made by hand.
            if self._recover:
                self._orphan(folder, folder.name)
            return
        try:
            document = Document.from_dict(payload)
        except Exception as exc:  # noqa: BLE001
            self._last_error = f"Unreadable meta.json in {folder.name}: {exc}"
            return
        if document.doc_id != folder.name:
            self._last_error = f"meta.json in {folder.name} names {document.doc_id}."
            return
        expected_status = "trashed" if folder.parent == self.trash_dir else None
        if expected_status and document.status != "trashed":
            document.status = "trashed"
        elif not expected_status and document.status == "trashed":
            document.status = "active"
        listed = self._listed_files(document)
        for item in folder.iterdir():
            if item.name == "meta.json" or item.name in listed or not self._recover:
                continue
            if item.name.endswith(".tmp"):
                _remove(item)
                continue
            self._orphan(item, f"{document.doc_id}/{item.name}")
        self._documents[document.doc_id] = document

    def _orphan(self, item: Path, label: str) -> None:
        target = self.trash_dir / "orphans" / f"{label.replace('/', '__')}-{uuid4().hex[:6]}"
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(item), str(target))

    @staticmethod
    def _listed_files(document: Document) -> set[str]:
        names: set[str] = set()
        for version in document.versions:
            for stored in version.stored_files():
                names.add(stored.file)
                if stored.text:
                    names.add(stored.text)
        return names

    def _rebuild_derived(self, *, save: bool = True) -> None:
        self._index.clear()
        self._hashes.clear()
        for document in self._documents.values():
            self._index_document(document)
        if save:
            self._save_catalog()
        else:
            self._catalog_stamp = _stamp(self.catalog_path)

    def _refresh_if_changed(self) -> None:
        """Reload every document when another process rewrote the catalog.

        Every writer saves the catalog after its meta files, so a changed catalog
        stamp means documents were added, changed, or removed elsewhere: an archive
        import from the command line, or another workspace sharing `root`.
        """

        if not self._started or _stamp(self.catalog_path) == self._catalog_stamp:
            return
        recover, self._recover = self._recover, False
        try:
            self._load_manifest()
            self._load_documents()
        finally:
            self._recover = recover
        self._rebuild_derived(save=False)

    def _index_document(self, document: Document) -> None:
        for version in document.versions:
            for stored in version.stored_files():
                self._hashes.setdefault(stored.sha256, (document.doc_id, version.version, stored.file))
        self._index.put(document, self._current_text(document))

    def _unindex_document(self, document: Document) -> None:
        self._index.drop(document.doc_id)
        for sha, (doc_id, _version, _file) in list(self._hashes.items()):
            if doc_id == document.doc_id:
                del self._hashes[sha]

    def _current_text(self, document: Document) -> str | None:
        if not document.versions:
            return None
        current = document.version()
        for stored in current.stored_files():
            if stored.text:
                text = _read_text_file(self._folder(document) / stored.text)
                if text:
                    return text
        return None

    def _save_catalog(self) -> None:
        _write_json(
            self.catalog_path,
            {
                "schema": SCHEMA_VERSION,
                "library_id": self.library_id,
                "documents": {
                    doc_id: document.to_dict()
                    for doc_id, document in sorted(self._documents.items())
                },
            },
        )
        self._catalog_stamp = _stamp(self.catalog_path)

    def _commit(self, document: Document) -> None:
        """Write one document's meta, then the catalog, then refresh its index entry."""

        folder = self._folder(document)
        folder.mkdir(parents=True, exist_ok=True)
        _write_json(folder / "meta.json", document.to_dict())
        self._documents[document.doc_id] = document
        self._unindex_document(document)
        self._index_document(document)
        self._save_catalog()

    # -- write lease ----------------------------------------------------------

    def lease_holder(self) -> tuple[int, str] | None:
        from aiix.runtime.shell_job_store import process_exists

        payload = _read_json(self.lock_path)
        if not isinstance(payload, dict):
            return None
        try:
            pid = int(payload["pid"])
            session_id = str(payload.get("session_id") or "")
        except (KeyError, TypeError, ValueError):
            return None
        if pid != os.getpid() and not process_exists(pid):
            return None
        return pid, session_id

    def _require_lease(self, session_id: str | None) -> None:
        """Claim the write lease on first write; refuse while another process holds it."""

        holder = self.lease_holder()
        if holder is not None and holder[0] != os.getpid():
            raise LibraryError(
                "The library is open for writing in another AIIX process; it is "
                "read-only here."
            )
        if holder is None:
            # Whoever held the lease before may have changed the library.
            self._refresh_if_changed()
            record = {"pid": os.getpid(), "session_id": session_id or ""}
            try:
                descriptor = os.open(self.lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            except FileExistsError:
                # Stale (dead pid) or unreadable: take it over.
                _write_json(self.lock_path, record)
            else:
                with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                    json.dump(record, handle)
            again = self.lease_holder()
            if again is None or again[0] != os.getpid():
                raise LibraryError(
                    "The library is open for writing in another AIIX process; it is "
                    "read-only here."
                )

    def release_lease(self) -> None:
        holder = self.lease_holder()
        if holder is not None and holder[0] == os.getpid():
            try:
                self.lock_path.unlink()
            except FileNotFoundError:
                pass

    # -- reads ----------------------------------------------------------------

    def get(self, doc_id: str) -> dict[str, Any]:
        with self._lock:
            self._refresh_if_changed()
            return self._document(doc_id).to_dict()

    def search(self, query: str, **filters: Any) -> list[dict[str, object]]:
        return self.search_report(query, **filters)["hits"]

    def search_report(
        self,
        query: str,
        *,
        kind: str | None = None,
        path_prefix: str = "/",
        tags: Iterable[str] = (),
        statuses: Iterable[str] | None = None,
        updated_after: str | None = None,
        updated_before: str | None = None,
        limit: int = 10,
    ) -> dict[str, Any]:
        """Search lexically, fused with vector similarity when an embedder is attached.

        Returns `{"hits", "semantic"}`; `semantic` says whether vectors were used.
        """

        resolved_statuses = tuple(
            normalize_choice(item, STATUSES, "Status") for item in (statuses or ())
        ) or ("active", "archived")
        filters = SearchFilters(
            kind=normalize_kind(kind) if kind else None,
            path_prefix=normalize_prefix(path_prefix),
            tags=tuple(normalize_tags(list(tags))),
            statuses=resolved_statuses,
            updated_after=updated_after or None,
            updated_before=updated_before or None,
        )
        query = str(query or "")
        limit = max(1, min(int(limit), 50))
        with self._lock:
            self._refresh_if_changed()
            lexical = self._index.rank(query, filters)
            embedder = self._embedder
            if embedder is None or not query.strip():
                hits = [self._index.hit(doc_id, query, score) for doc_id, score in lexical[:limit]]
                for hit in hits:
                    hit["match"] = "lexical"
                return {"hits": hits, "semantic": self._semantic_off(query)}
            eligible: dict[str, str] = {}
            skipped_confidential = 0
            for document in self._index.admitted(filters):
                if document.sensitivity == "confidential" and not self.embedding.include_confidential:
                    skipped_confidential += 1
                    continue
                eligible[document.doc_id] = self._embed_input(document)
            pending = [
                (doc_id, text)
                for doc_id, text in eligible.items()
                if self._vectors.get(doc_id, ("",))[0] != input_hash(text)
            ]
        batch = pending[: self.embedding.max_per_search]
        try:
            query_vector = normalize(_embed(embedder, [query])[0])
            fresh: dict[str, tuple[str, list[float]]] = {}
            size = self.embedding.batch_size
            for offset in range(0, len(batch), size):
                chunk = batch[offset : offset + size]
                vectors = _embed(embedder, [text for _doc_id, text in chunk])
                for (doc_id, text), vector in zip(chunk, vectors):
                    fresh[doc_id] = (input_hash(text), normalize(vector))
        except Exception as exc:  # noqa: BLE001 - fall back to lexical search
            with self._lock:
                hits = [self._index.hit(doc_id, query, score) for doc_id, score in lexical[:limit]]
            for hit in hits:
                hit["match"] = "lexical"
            return {
                "hits": hits,
                "semantic": {
                    "used": False,
                    "reason": f"the embedder failed: {type(exc).__name__}: {exc}"[:300],
                },
            }
        with self._lock:
            if self._embedder is embedder:
                self._vectors.update(fresh)
                if fresh:
                    self._save_vectors()
            similarities: list[tuple[float, str]] = []
            for doc_id, text in eligible.items():
                cached = fresh.get(doc_id) or self._vectors.get(doc_id)
                if cached is None or cached[0] != input_hash(text):
                    continue
                if doc_id not in self._documents:
                    continue
                similarity = cosine(query_vector, cached[1])
                if similarity >= self.embedding.min_similarity:
                    similarities.append((similarity, doc_id))
            similarities.sort(reverse=True)
            lexical_ids = [doc_id for doc_id, _score in lexical]
            semantic_ids = [doc_id for _similarity, doc_id in similarities]
            fused = fuse([lexical_ids, semantic_ids])
            similarity_of = {doc_id: value for value, doc_id in similarities}
            lexical_set = set(lexical_ids)
            ordered = sorted(
                fused.items(),
                key=lambda item: (item[1], self._documents[item[0]].updated_at),
                reverse=True,
            )
            hits = []
            for doc_id, score in ordered[:limit]:
                hit = self._index.hit(doc_id, query, score)
                in_lexical = doc_id in lexical_set
                in_semantic = doc_id in similarity_of
                hit["match"] = "both" if in_lexical and in_semantic else (
                    "lexical" if in_lexical else "semantic"
                )
                if in_semantic:
                    hit["similarity"] = round(similarity_of[doc_id], 4)
                hits.append(hit)
            return {
                "hits": hits,
                "semantic": {
                    "used": True,
                    "model_id": str(embedder.model_id),
                    "embedded_now": len(fresh),
                    "not_yet_embedded": len(pending) - len(batch),
                    "skipped_confidential": skipped_confidential,
                },
            }

    def set_embedder(self, embedder: Any) -> None:
        """Attach (or with None, detach) the embedder that enables semantic search."""

        if embedder is not None:
            check_embedder(embedder)
        with self._lock:
            self._embedder = embedder
            self._embedder_error = ""
            self._vectors = {}
            if self._started:
                self._load_vectors()

    def semantic_status(self) -> dict[str, Any]:
        with self._lock:
            if self._embedder is None:
                return self._semantic_off("x")
            return {
                "used": True,
                "model_id": str(self._embedder.model_id),
                "vectors": len(self._vectors),
            }

    def _semantic_off(self, query: str) -> dict[str, Any]:
        if self._embedder is None:
            if self._embedder_error:
                reason = f"the embedding provider failed to load: {self._embedder_error}"
            elif self.embedding.provider:
                reason = f"embedding provider '{self.embedding.provider}' is not loaded"
            else:
                reason = "no embedding provider is configured"
        else:
            reason = "no query text"
        return {"used": False, "reason": reason}

    def _embed_input(self, document: Document) -> str:
        parts = [document.title, document.path, " ".join(document.tags), document.summary]
        text = self._index.text_of(document.doc_id)
        if text:
            parts.append(text)
        return "\n".join(part for part in parts if part)[: self.embedding.input_chars]

    def _load_vectors(self) -> None:
        self._vectors = {}
        if self._embedder is None:
            return
        payload = _read_json(self.vectors_path)
        if not isinstance(payload, dict) or payload.get("model_id") != str(self._embedder.model_id):
            return
        entries = payload.get("vectors")
        if not isinstance(entries, dict):
            return
        for doc_id, item in entries.items():
            try:
                self._vectors[str(doc_id)] = (str(item["input"]), normalize(item["vector"]))
            except (KeyError, TypeError, ValueError):
                continue

    def _save_vectors(self) -> None:
        """Persist the cache when this process may write the library."""

        holder = self.lease_holder()
        if holder is not None and holder[0] != os.getpid():
            return
        _write_json(
            self.vectors_path,
            {
                "schema": SCHEMA_VERSION,
                "model_id": str(self._embedder.model_id),
                "vectors": {
                    doc_id: {"input": key, "vector": [round(value, 6) for value in vector]}
                    for doc_id, (key, vector) in sorted(self._vectors.items())
                    if doc_id in self._documents
                },
            },
        )

    def tree(self, path_prefix: str = "/", depth: int = 2) -> dict[str, Any]:
        """Show folders (with document counts) and documents under one prefix."""

        prefix = normalize_prefix(path_prefix)
        depth = max(1, min(int(depth), 6))
        base_parts = [] if prefix == "/" else prefix.strip("/").split("/")
        folders: dict[str, int] = {}
        documents: list[dict[str, Any]] = []
        with self._lock:
            self._refresh_if_changed()
            for document in self._documents.values():
                if document.status == "trashed" or not path_in_prefix(document.path, prefix):
                    continue
                parts = document.path.strip("/").split("/")
                relative = parts[len(base_parts) :]
                if not relative:
                    documents.append(document.summary_dict())
                    continue
                for level in range(1, min(depth, len(relative)) + 1):
                    if level == len(relative):
                        break
                    folder = "/" + "/".join(parts[: len(base_parts) + level])
                    folders[folder] = folders.get(folder, 0) + 1
                if len(relative) <= depth:
                    documents.append(document.summary_dict())
        return {
            "prefix": prefix,
            "depth": depth,
            "folders": [
                {"path": path, "documents": count} for path, count in sorted(folders.items())
            ],
            "documents": sorted(documents, key=lambda item: str(item["path"])),
        }

    def read(
        self,
        doc_id: str,
        *,
        version: int | None = None,
        rendition: str | None = None,
        offset: int = 0,
        limit: int = DEFAULT_READ_LIMIT,
        session_id: str | None = None,
    ) -> dict[str, Any]:
        offset = max(0, int(offset))
        limit = max(1, min(int(limit), MAX_READ_LIMIT))
        with self._lock:
            self._refresh_if_changed()
            document = self._document(doc_id)
            selected_version, stored = self._select(document, version, rendition)
            if not stored.text:
                raise LibraryError(
                    f"{document.doc_id} v{selected_version.version} {stored.file} has no "
                    "extracted text; rely on its summary, or check it out and inspect "
                    "it with the shell."
                )
            text = _read_text_file(self._folder(document) / stored.text) or ""
            self._touch(document, session_id)
        chunk = text[offset : offset + limit]
        next_offset = offset + len(chunk)
        return {
            "doc_id": document.doc_id,
            "version": selected_version.version,
            "file": stored.file,
            "offset": offset,
            "text": chunk,
            "total_chars": len(text),
            "next_offset": next_offset if next_offset < len(text) else None,
        }

    def _touch(self, document: Document, session_id: str | None) -> None:
        """Record a read. Skipped when this process cannot write the library."""

        try:
            self._require_lease(session_id)
        except LibraryError:
            return
        document.last_accessed_at = utc_now_iso()
        _write_json(self._folder(document) / "meta.json", document.to_dict())

    def _document(self, doc_id: str) -> Document:
        document = self._documents.get(require_doc_id(doc_id))
        if document is None:
            raise LibraryError(f"No document {doc_id} in the library.")
        return document

    @staticmethod
    def _select(
        document: Document,
        version: int | None,
        rendition: str | None,
    ) -> tuple[Version, StoredFile]:
        selected = document.version(version)
        if not rendition:
            return selected, selected
        wanted = str(rendition).strip().lower().lstrip(".")
        for item in selected.renditions:
            if Path(item.file).suffix.lower().lstrip(".") == wanted or item.media_type == wanted:
                return selected, item
        raise LibraryError(
            f"{document.doc_id} v{selected.version} has no '{rendition}' rendition."
        )

    # -- imports --------------------------------------------------------------

    def check_import_source(self, source: Path) -> Path:
        """Validate a file to import: a regular file, in bounds, not library internals."""

        if source.is_symlink():
            raise LibraryError(f"{source} is a symbolic link; import the file it points to.")
        resolved = source.expanduser().resolve()
        if not resolved.exists():
            raise LibraryError(f"{resolved} does not exist.")
        if resolved.is_dir():
            raise LibraryError(
                f"{resolved} is a folder; list it with the shell and import its files."
            )
        if not resolved.is_file():
            raise LibraryError(f"{resolved} is not a regular file.")
        inside_desks = _is_within(resolved, self.desk_root)
        if _is_within(resolved, self.root) and not inside_desks:
            raise LibraryError(
                "Files already inside the library cannot be imported; check the "
                "document out to your desk instead."
            )
        size = resolved.stat().st_size
        if size > self.max_file_bytes:
            raise LibraryError(
                f"{resolved.name} is {size} bytes; the limit is {self.max_file_bytes}."
            )
        return resolved

    def import_file(
        self,
        source: Path,
        *,
        session_id: str | None,
        fields: dict[str, Any],
        doc_id: str | None = None,
        as_rendition: bool = False,
        version: int | None = None,
        source_kind: str | None = None,
        note: str = "",
        allow_duplicate: bool = False,
    ) -> dict[str, Any]:
        """File one existing file as a new document, a new version, or a rendition."""

        resolved = self.check_import_source(Path(source))
        kind = source_kind or ("agent_written" if _is_within(resolved, self.desk_root) else "user_file")
        stage = self._new_stage()
        try:
            staged = stage / ("payload" + _suffix(resolved))
            shutil.copy2(resolved, staged)
            return self._publish(
                staged,
                media_type=media_type_for(resolved),
                session_id=session_id,
                fields=fields,
                doc_id=doc_id,
                as_rendition=as_rendition,
                version=version,
                source={"kind": kind, "original_name": resolved.name},
                note=note,
                allow_duplicate=allow_duplicate,
            )
        finally:
            _remove(stage)

    def write_text(
        self,
        content: str,
        *,
        media_type: str,
        session_id: str | None,
        fields: dict[str, Any],
        doc_id: str | None = None,
        note: str = "",
        allow_duplicate: bool = False,
    ) -> dict[str, Any]:
        """File agent-written text as a new document or a new version."""

        media = normalize_choice(media_type, ("text/markdown", "text/plain"), "media_type")
        text = str(content or "")
        if not text.strip():
            raise LibraryError("There is no content to file.")
        encoded = text.encode("utf-8")
        if len(encoded) > self.max_file_bytes:
            raise LibraryError(f"The content exceeds the {self.max_file_bytes}-byte limit.")
        stage = self._new_stage()
        try:
            staged = stage / ("payload" + (".md" if media == "text/markdown" else ".txt"))
            staged.write_bytes(encoded)
            return self._publish(
                staged,
                media_type=media,
                session_id=session_id,
                fields=fields,
                doc_id=doc_id,
                as_rendition=False,
                version=None,
                source={"kind": "agent_written"},
                note=note,
                allow_duplicate=allow_duplicate,
            )
        finally:
            _remove(stage)

    def _new_stage(self) -> Path:
        stage = self.staging_dir / f"stage_{uuid4().hex[:12]}"
        stage.mkdir(parents=True, exist_ok=False)
        return stage

    def _publish(
        self,
        staged: Path,
        *,
        media_type: str,
        session_id: str | None,
        fields: dict[str, Any],
        doc_id: str | None,
        as_rendition: bool,
        version: int | None,
        source: dict[str, str],
        note: str,
        allow_duplicate: bool,
    ) -> dict[str, Any]:
        sha = _sha256(staged)
        size = staged.stat().st_size
        extraction = extract_text(
            staged,
            media_type,
            self.extract_max_chars,
            self.extract_timeout_seconds,
            self.ocr,
        )
        if extraction.text is not None:
            staged.with_name("text.txt").write_text(extraction.text, encoding="utf-8")
        source_info = {
            "kind": normalize_choice(source.get("kind"), SOURCE_KINDS, "Source kind"),
            **{key: value for key, value in source.items() if key != "kind" and value},
        }
        if session_id:
            source_info["session_id"] = session_id
        if note:
            source_info["note"] = normalize_note(note)
        with self._lock:
            existing = self._hashes.get(sha)
            if existing is not None and not allow_duplicate:
                owner = self._documents.get(existing[0])
                return {
                    "status": "duplicate",
                    "duplicate_of": {
                        "doc_id": existing[0],
                        "version": existing[1],
                        "file": existing[2],
                        "title": owner.title if owner else "",
                        "path": owner.path if owner else "",
                    },
                    "message": (
                        "Identical bytes are already filed; nothing was stored. Pass "
                        "allow_duplicate to store a copy (link it with same_as)."
                    ),
                }
            self._require_lease(session_id)
            now = utc_now_iso()
            if as_rendition:
                if not doc_id:
                    raise LibraryError("A rendition needs the doc_id of the document it renders.")
                document = self._document(doc_id)
                self._require_not_trashed(document)
                target = document.version(version)
                suffix = staged.suffix
                taken = {Path(item.file).suffix for item in target.stored_files()}
                if suffix in taken:
                    raise LibraryError(
                        f"v{target.version} already has a '{suffix}' file; a changed "
                        "rendition needs a new version, never an in-place update."
                    )
                name = f"v{target.version}{suffix}"
                stored = StoredFile(
                    file=name,
                    media_type=media_type,
                    sha256=sha,
                    bytes=size,
                    added_at=now,
                    text=self._place(staged, document, name, f"{name}.text.txt"),
                )
                target.renditions.append(stored)
                document.updated_at = now
                self._commit(document)
                return {
                    "status": "rendition_added",
                    "doc_id": document.doc_id,
                    "version": target.version,
                    "file": name,
                    "text_extracted": stored.text is not None,
                    **extraction.report(),
                    "document": document.summary_dict(),
                }
            if doc_id:
                document = self._document(doc_id)
                self._require_not_trashed(document)
                self._apply_fields(document, fields, require_all=False)
                number = max((item.version for item in document.versions), default=0) + 1
                status = "version_added"
            else:
                document = Document(
                    doc_id=self._unused_doc_id(),
                    title="",
                    path="",
                    kind="",
                    summary="",
                    created_at=now,
                    updated_at=now,
                )
                self._apply_fields(document, fields, require_all=True)
                number = 1
                status = "created"
            name = f"v{number}{staged.suffix}"
            new_version = Version(
                file=name,
                media_type=media_type,
                sha256=sha,
                bytes=size,
                added_at=now,
                version=number,
                source=source_info,
            )
            new_version.text = self._place(
                staged, document, name, f"v{number}.text.txt"
            )
            document.versions.append(new_version)
            document.current_version = number
            document.updated_at = now
            self._commit(document)
            return {
                "status": status,
                "doc_id": document.doc_id,
                "version": number,
                "file": name,
                "text_extracted": new_version.text is not None,
                **extraction.report(),
                "document": document.summary_dict(),
            }

    def _place(
        self,
        staged: Path,
        document: Document,
        name: str,
        text_name: str,
    ) -> str | None:
        """Move a staged payload (and its extracted text) into the document folder."""

        folder = self._folder(document)
        folder.mkdir(parents=True, exist_ok=True)
        if (folder / name).exists():
            raise LibraryError(f"{document.doc_id}/{name} already exists.")
        os.replace(staged, folder / name)
        text = staged.with_name("text.txt")
        if not text.exists():
            return None
        os.replace(text, folder / text_name)
        return text_name

    def _unused_doc_id(self) -> str:
        while True:
            candidate = new_doc_id()
            if candidate not in self._documents:
                return candidate

    @staticmethod
    def _require_not_trashed(document: Document) -> None:
        if document.status == "trashed":
            raise LibraryError(
                f"{document.doc_id} is in the trash; restore it with "
                "xlibrary_update(status='active') first."
            )

    def _apply_fields(
        self,
        document: Document,
        fields: dict[str, Any],
        *,
        require_all: bool,
    ) -> None:
        def given(name: str) -> bool:
            return name in fields and fields[name] is not None

        if require_all:
            missing = [
                name for name in ("title", "path", "kind", "summary") if not given(name)
            ]
            if missing:
                raise LibraryError(
                    "A new document needs " + ", ".join(missing) + "."
                )
        if given("title"):
            document.title = normalize_title(fields["title"])
        if given("path"):
            path = normalize_path(fields["path"])
            self._require_free_path(path, document.doc_id)
            document.path = path
        if given("kind"):
            document.kind = normalize_kind(fields["kind"])
        if given("tags"):
            document.tags = normalize_tags(fields["tags"])
        if given("summary"):
            summary = normalize_summary(fields["summary"])
            _refuse_secret(summary, "summary")
            document.summary = summary
        if given("sensitivity"):
            document.sensitivity = normalize_choice(
                fields["sensitivity"], SENSITIVITIES, "Sensitivity"
            )
        if given("relations"):
            raw = fields["relations"]
            if not isinstance(raw, list):
                raise LibraryError("Relations must be a list.")
            relations = [Relation.parse(item) for item in raw]
            for relation in relations:
                if relation.doc_id == document.doc_id:
                    raise LibraryError("A document cannot relate to itself.")
                self._document(relation.doc_id)
            document.relations = relations

    def _require_free_path(self, path: str, doc_id: str) -> None:
        for other in self._documents.values():
            if other.doc_id != doc_id and other.status != "trashed" and other.path == path:
                raise LibraryError(
                    f"{path} is already {other.doc_id} ('{other.title}'). File a new "
                    "version with doc_id, or choose another path."
                )

    # -- metadata, trash, purge ----------------------------------------------

    def update(
        self,
        doc_id: str,
        changes: dict[str, Any],
        *,
        session_id: str | None,
    ) -> dict[str, Any]:
        with self._lock:
            document = self._document(doc_id)
            self._require_lease(session_id)
            status = changes.get("status")
            restoring = False
            if status is not None:
                status = normalize_choice(status, ("active", "archived"), "Status")
                if document.status == "trashed":
                    restoring = True
                    self._require_free_path(
                        normalize_path(changes.get("path") or document.path), document.doc_id
                    )
            elif document.status == "trashed":
                self._require_not_trashed(document)
            self._apply_fields(document, changes, require_all=False)
            cleared: list[int] = []
            for number in changes.get("clear_integrity") or []:
                target = document.version(int(number))
                for stored in target.stored_files():
                    stored.integrity = None
                cleared.append(target.version)
            if restoring:
                source = self._folder(document)
                document.status = status
                document.trashed_at = None
                shutil.move(str(source), str(self._folder(document)))
            elif status is not None:
                document.status = status
            document.updated_at = utc_now_iso()
            self._commit(document)
            result = {"status": "updated", "document": document.summary_dict()}
            if restoring:
                result["restored"] = True
            if cleared:
                result["integrity_cleared"] = cleared
            return result

    def remove(self, doc_id: str, *, session_id: str | None) -> dict[str, Any]:
        with self._lock:
            document = self._document(doc_id)
            if document.status == "trashed":
                return {"status": "already_trashed", "document": document.summary_dict()}
            self._require_lease(session_id)
            source = self._folder(document)
            document.status = "trashed"
            document.trashed_at = utc_now_iso()
            target = self._folder(document)
            if target.exists():
                raise LibraryError(f"trash/{document.doc_id} already exists.")
            shutil.move(str(source), str(target))
            document.updated_at = document.trashed_at
            self._commit(document)
            return {"status": "trashed", "document": document.summary_dict()}

    def purge(self, doc_ids: Iterable[str], *, session_id: str | None) -> dict[str, Any]:
        """Permanently delete trashed documents. Nothing outside the trash is touched."""

        wanted = [require_doc_id(item) for item in doc_ids]
        if not wanted:
            raise LibraryError("Name the trashed documents to purge.")
        with self._lock:
            documents = [self._document(item) for item in wanted]
            active = [item.doc_id for item in documents if item.status != "trashed"]
            if active:
                raise LibraryError(
                    "Only trashed documents can be purged; remove these first: "
                    + ", ".join(active)
                )
            self._require_lease(session_id)
            purged: list[dict[str, str]] = []
            for document in documents:
                shutil.rmtree(self._folder(document), ignore_errors=False)
                self._unindex_document(document)
                del self._documents[document.doc_id]
                purged.append({"doc_id": document.doc_id, "title": document.title})
            gone = {item["doc_id"] for item in purged}
            for other in list(self._documents.values()):
                kept = [item for item in other.relations if item.doc_id not in gone]
                if len(kept) != len(other.relations):
                    other.relations = kept
                    other.updated_at = utc_now_iso()
                    self._commit(other)
            self._save_catalog()
            return {"status": "purged", "purged": purged}

    def trashed(self, doc_ids: Iterable[str]) -> list[dict[str, Any]]:
        """Describe the named documents for a purge confirmation."""

        with self._lock:
            return [
                self._document(item).summary_dict()
                for item in doc_ids
                if require_doc_id(item) in self._documents
            ]

    # -- copies out -----------------------------------------------------------

    def checkout(
        self,
        doc_id: str,
        destination_dir: Path,
        *,
        version: int | None = None,
        rendition: str | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            document = self._document(doc_id)
            selected, stored = self._select(document, version, rendition)
            source = self._folder(document) / stored.file
            if not source.is_file():
                raise LibraryError(
                    f"{document.doc_id} {stored.file} is missing from the library; run "
                    "xlibrary_verify on it."
                )
            directory = Path(destination_dir)
            directory.mkdir(parents=True, exist_ok=True)
            target = _unique(directory / f"{document.doc_id}-v{selected.version}{Path(stored.file).suffix}")
            shutil.copy2(source, target)
        return {
            "doc_id": document.doc_id,
            "version": selected.version,
            "file": stored.file,
            "path": str(target),
        }

    def export(
        self,
        doc_id: str,
        destination: Path,
        *,
        version: int | None = None,
        rendition: str | None = None,
    ) -> dict[str, Any]:
        """Copy a version out of the library. Never overwrites an existing file."""

        with self._lock:
            document = self._document(doc_id)
            selected, stored = self._select(document, version, rendition)
            source = self._folder(document) / stored.file
            if not source.is_file():
                raise LibraryError(
                    f"{document.doc_id} {stored.file} is missing from the library; run "
                    "xlibrary_verify on it."
                )
            target = Path(destination)
            suffix = Path(stored.file).suffix
            if target.is_dir() or not target.suffix:
                target.mkdir(parents=True, exist_ok=True)
                target = target / (_slug(document.title) + suffix)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
            if _is_within(target.resolve(), self.root):
                raise LibraryError("Exports cannot be written inside the library.")
            target = _unique(target)
            shutil.copy2(source, target)
        return {
            "doc_id": document.doc_id,
            "version": selected.version,
            "file": stored.file,
            "path": str(target),
        }

    def export_bundle(
        self,
        path_prefix: str,
        destination: Path,
        *,
        include_renditions: bool = False,
    ) -> dict[str, Any]:
        """Zip the current version of every live document under a path prefix.

        The archive mirrors the logical paths and carries a `manifest.json`. It is
        written beside the target under a temporary name, then renamed; an existing
        file is never overwritten.
        """

        prefix = normalize_prefix(path_prefix)
        with self._lock:
            documents = sorted(
                (
                    item
                    for item in self._documents.values()
                    if item.status != "trashed" and path_in_prefix(item.path, prefix)
                ),
                key=lambda item: (item.path, item.doc_id),
            )
            if not documents:
                raise LibraryError(f"No live documents under {prefix}.")
            entries: list[tuple[str, Path, Document, Version, StoredFile]] = []
            used: set[str] = set()
            for document in documents:
                current = document.version()
                files = list(current.stored_files()) if include_renditions else [current]
                for stored in files:
                    suffix = Path(stored.file).suffix
                    base = f"{document.path.strip('/')}/{_slug(document.title)}"
                    name = base + suffix
                    if name.casefold() in used:
                        name = f"{base}-{document.doc_id}{suffix}"
                    used.add(name.casefold())
                    entries.append(
                        (name, self._folder(document) / stored.file, document, current, stored)
                    )
            if len(entries) > self.bundle_max_files:
                raise LibraryError(
                    f"{len(entries)} files under {prefix} exceed the bundle limit of "
                    f"{self.bundle_max_files}; export a narrower prefix."
                )
            library_id = self.library_id
        target = Path(destination)
        if target.is_dir() or target.suffix.lower() != ".zip":
            target.mkdir(parents=True, exist_ok=True)
            stem = _slug(prefix.strip("/").replace("/", "-")) if prefix != "/" else "library"
            target = target / f"{stem}-{utc_now_iso()[:10]}.zip"
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
        if _is_within(target.resolve(), self.root):
            raise LibraryError("Exports cannot be written inside the library.")
        target = _unique(target)
        partial = target.with_name(target.name + f".{uuid4().hex[:6]}.tmp")
        manifest: dict[str, dict[str, Any]] = {}
        missing: list[dict[str, Any]] = []
        written = 0
        try:
            with zipfile.ZipFile(partial, "w", compression=zipfile.ZIP_DEFLATED) as archive:
                for name, source, document, current, stored in entries:
                    if not source.is_file():
                        missing.append({"doc_id": document.doc_id, "file": stored.file})
                        continue
                    archive.write(source, name)
                    written += 1
                    record = manifest.setdefault(
                        document.doc_id,
                        {
                            "doc_id": document.doc_id,
                            "title": document.title,
                            "path": document.path,
                            "kind": document.kind,
                            "sensitivity": document.sensitivity,
                            "version": current.version,
                            "files": [],
                        },
                    )
                    record["files"].append(
                        {
                            "name": name,
                            "file": stored.file,
                            "media_type": stored.media_type,
                            "sha256": stored.sha256,
                            "bytes": stored.bytes,
                            "rendition": stored is not current,
                        }
                    )
                archive.writestr(
                    "manifest.json",
                    json.dumps(
                        {
                            "library_id": library_id,
                            "path_prefix": prefix,
                            "exported_at": utc_now_iso(),
                            "documents": list(manifest.values()),
                            "missing": missing,
                        },
                        indent=2,
                        ensure_ascii=False,
                    ),
                )
            os.replace(partial, target)
        finally:
            if partial.exists():
                partial.unlink()
        return {
            "path": str(target),
            "path_prefix": prefix,
            "documents": len(manifest),
            "files": written,
            "bytes": target.stat().st_size,
            "confidential": sum(
                1 for record in manifest.values() if record["sensitivity"] == "confidential"
            ),
            "missing": missing,
        }

    # -- integrity ------------------------------------------------------------

    def verify(
        self,
        *,
        doc_id: str | None = None,
        path_prefix: str | None = None,
        mode: str = "size",
        session_id: str | None = None,
        cancelled=None,
    ) -> dict[str, Any]:
        """Compare stored files with their records; flag and report mismatches.

        A hash-mode check also clears flags on files whose bytes again match their
        recorded hash. Nothing else is changed: found bytes are never re-recorded.
        """

        mode = normalize_choice(mode, ("size", "hash"), "Mode")
        with self._lock:
            if doc_id:
                scope = [self._document(doc_id)]
            else:
                prefix = normalize_prefix(path_prefix)
                scope = [
                    item
                    for item in self._documents.values()
                    if item.status != "trashed" and path_in_prefix(item.path, prefix)
                ]
            scope_ids = [item.doc_id for item in scope]
        started = time.monotonic()
        findings: list[dict[str, Any]] = []
        checked_files = 0
        checked_documents = 0
        cleared: list[dict[str, Any]] = []
        flags_unsaved = False
        for current_id in scope_ids:
            if cancelled is not None and cancelled():
                break
            with self._lock:
                document = self._documents.get(current_id)
                if document is None:
                    continue
                folder = self._folder(document)
                changed = False
                for version in document.versions:
                    for stored in version.stored_files():
                        checked_files += 1
                        path = folder / stored.file
                        if not path.is_file():
                            problem = "missing"
                            found = None
                        elif path.stat().st_size != stored.bytes:
                            problem = "modified"
                            found = {"bytes": path.stat().st_size}
                        elif mode == "hash" and _sha256(path) != stored.sha256:
                            problem = "modified"
                            found = {"sha256": "differs"}
                        else:
                            problem = None
                            found = None
                        if problem is None:
                            if mode == "hash" and stored.integrity:
                                stored.integrity = None
                                changed = True
                                cleared.append(
                                    {"doc_id": document.doc_id, "version": version.version, "file": stored.file}
                                )
                            continue
                        findings.append(
                            {
                                "doc_id": document.doc_id,
                                "version": version.version,
                                "file": stored.file,
                                "problem": problem,
                                "expected": {"bytes": stored.bytes, "sha256": stored.sha256},
                                "found": found,
                            }
                        )
                        if stored.integrity != problem:
                            stored.integrity = problem
                            changed = True
                listed = self._listed_files(document)
                if folder.is_dir():
                    for item in folder.iterdir():
                        if item.name != "meta.json" and item.name not in listed:
                            findings.append(
                                {
                                    "doc_id": document.doc_id,
                                    "file": item.name,
                                    "problem": "unlisted",
                                }
                            )
                if changed:
                    try:
                        self._require_lease(session_id)
                    except LibraryError:
                        # Read-only here: report, and leave flags for a writer.
                        flags_unsaved = True
                    else:
                        self._commit(document)
                checked_documents += 1
        result: dict[str, Any] = {
            "mode": mode,
            "scope": doc_id or normalize_prefix(path_prefix),
            "documents_checked": checked_documents,
            "files_checked": checked_files,
            "findings": findings,
            "seconds": round(time.monotonic() - started, 3),
        }
        if checked_documents < len(scope_ids):
            result["cancelled"] = True
            result["documents_in_scope"] = len(scope_ids)
        if cleared:
            result["flags_cleared"] = cleared
        if flags_unsaved:
            result["flags_saved"] = False
            result["note"] = (
                "Another AIIX process holds the library's write lease, so integrity "
                "flags were reported but not saved."
            )
        return result

    # -- summaries ------------------------------------------------------------

    def recent(self, limit: int = 10) -> list[dict[str, Any]]:
        """Return the most recently changed or read live documents, newest first."""

        with self._lock:
            self._refresh_if_changed()
            live = [item for item in self._documents.values() if item.status != "trashed"]
            live.sort(
                key=lambda item: max(item.updated_at, item.last_accessed_at or ""),
                reverse=True,
            )
            return [
                {
                    "doc_id": item.doc_id,
                    "path": item.path,
                    "title": item.title,
                    "kind": item.kind,
                    "sensitivity": item.sensitivity,
                    "status": item.status,
                }
                for item in live[: max(0, int(limit))]
            ]

    def stats(self) -> dict[str, Any]:
        with self._lock:
            self._refresh_if_changed()
            live = [item for item in self._documents.values() if item.status != "trashed"]
            top: dict[str, int] = {}
            for item in live:
                head = item.path.strip("/").split("/")[0]
                top[head] = top.get(head, 0) + 1
            return {
                "library_id": self.library_id,
                "documents": len(live),
                "trashed": len(self._documents) - len(live),
                "top_level": dict(sorted(top.items())),
            }


def _positive_int(value: object, label: str) -> int:
    try:
        parsed = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError) as exc:
        raise LibraryError(f"xlibrary {label} must be an integer.") from exc
    if parsed < 1:
        raise LibraryError(f"xlibrary {label} must be at least 1.")
    return parsed


def _suffix(path: Path) -> str:
    suffix = path.suffix.lower()
    return suffix if _SUFFIX.match(suffix) else ".bin"


def _slug(text: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return slug[:80] or "document"


def _unique(target: Path) -> Path:
    if not target.exists():
        return target
    for index in range(1, 10_000):
        candidate = target.with_name(f"{target.stem}-{index}{target.suffix}")
        if not candidate.exists():
            return candidate
    raise LibraryError(f"No free file name near {target}.")


def _is_within(path: Path, root: Path) -> bool:
    try:
        resolved_root = root.resolve()
    except OSError:
        return False
    return path == resolved_root or resolved_root in path.parents


def _stamp(path: Path) -> tuple[int, int] | None:
    try:
        info = path.stat()
    except OSError:
        return None
    return info.st_mtime_ns, info.st_size


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(_HASH_CHUNK), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError, UnicodeDecodeError, OSError):
        return None


def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f"{path.name}.{uuid4().hex[:8]}.tmp")
    temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(temporary, path)


def _read_text_file(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8")
    except (FileNotFoundError, OSError, UnicodeDecodeError):
        return None


def _remove(path: Path) -> None:
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path, ignore_errors=True)
    else:
        try:
            path.unlink()
        except FileNotFoundError:
            pass


def _refuse_secret(text: str, label: str) -> None:
    from aiix.security.secret_detection import looks_like_secret

    if looks_like_secret(text):
        raise LibraryError(
            f"The {label} looks like it contains a credential; the library never "
            "stores credentials."
        )


def _embed(embedder: Any, texts: list[str]) -> list[Any]:
    vectors = list(embedder.embed(texts))
    if len(vectors) != len(texts):
        raise ValueError(f"the embedder returned {len(vectors)} vectors for {len(texts)} texts")
    return vectors
