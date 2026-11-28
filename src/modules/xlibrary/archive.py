"""Portable library archives: the whole library (or a branch) as one verified zip.

An archive (`*.xlib`) is a faithful copy made to be loaded back, unlike the
user-facing bundle of `xlibrary_export`. Layout inside the zip:

    archive.json            format, versions, library_id, scope, and the sha256 and
                            size of every other entry
    memory.json             library memory (whole-library exports only)
    docs/<doc_id>/meta.json each document's record, trashed ones included on request
    docs/<doc_id>/v<N>...   its payload files, renditions, and extracted text

Never included: the write lease, desks, staging, and the derived `catalog.json` and
`vectors.json`, which belong to one machine or one embedding model and are rebuilt.

Importing treats the archive as untrusted input. Only the names above are accepted,
every entry must match the manifest's hash and size, totals are capped, nothing is
extracted with zip paths, and nothing in it is run. `restore` loads an archive into
an empty library and keeps its identity; `merge` adds it to an existing library,
skipping documents whose files are all already filed, re-keying colliding doc ids,
renaming colliding paths, and keeping only relations among documents it can resolve.
Design: `docs/xlibrary-design.md` §20.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from aiix.domain.protocol import utc_now_iso

from .memory import LibraryMemory
from .model import (
    SCHEMA_VERSION,
    Document,
    LibraryError,
    Relation,
    normalize_choice,
    normalize_kind,
    normalize_path,
    normalize_prefix,
    normalize_summary,
    normalize_tags,
    normalize_title,
    path_in_prefix,
    require_doc_id,
)
from .store import (
    LibraryStore,
    _is_within,
    _read_json,
    _refuse_secret,
    _remove,
    _sha256,
    _unique,
    _write_json,
)

ARCHIVE_FORMAT = "aiix.xlibrary.archive"
ARCHIVE_FORMAT_VERSION = 1
ARCHIVE_SUFFIX = ".xlib"
ARCHIVE_MANIFEST = "archive.json"
ARCHIVE_MEMORY = "memory.json"
IMPORT_MODES = ("merge", "restore")
DEFAULT_ARCHIVE_MAX_BYTES = 20 * 1024**3
DEFAULT_ARCHIVE_MAX_FILES = 200_000
_MAX_JSON_BYTES = 32 * 1024 * 1024
_CHUNK = 1024 * 1024
# v<N>[.<ext>][.text.txt]: every payload, rendition, and text name the store writes.
_FILE_NAME = re.compile(r"^v[1-9][0-9]{0,5}(\.[a-z0-9][a-z0-9_-]{0,15})?(\.text\.txt)?$")
_ENTRY = re.compile(r"^docs/(doc_[a-z2-7]{12})/([^/]+)$")


class ArchiveDamaged(LibraryError):
    """An entry's bytes do not match the archive's own manifest."""


def export_archive(
    store: LibraryStore,
    destination: Path,
    *,
    path_prefix: str = "/",
    include_trash: bool = False,
    exclude_confidential: bool = False,
) -> dict[str, Any]:
    """Write the library (or one branch of it) to a new `.xlib` archive.

    Holds the store lock throughout, so the snapshot is consistent within this
    process. Writes beside the target under a temporary name, then renames; an
    existing file is never overwritten.
    """

    prefix = normalize_prefix(path_prefix)
    target = _archive_target(store, Path(destination), prefix)
    partial = target.with_name(target.name + f".{os.getpid()}.tmp")
    files: dict[str, dict[str, Any]] = {}
    report: dict[str, Any] = {
        "documents": 0,
        "trashed": 0,
        "confidential": 0,
        "skipped": [],
        "modified": [],
        "text_missing": 0,
    }
    with store._lock:
        store._refresh_if_changed()
        documents = sorted(
            (
                item
                for item in store._documents.values()
                if path_in_prefix(item.path, prefix)
                and (include_trash or item.status != "trashed")
                and not (exclude_confidential and item.sensitivity == "confidential")
            ),
            key=lambda item: (item.path, item.doc_id),
        )
        try:
            with zipfile.ZipFile(partial, "w", compression=zipfile.ZIP_DEFLATED) as archive:
                for document in documents:
                    _export_document(store, archive, document, files, report)
                memory_included = False
                if prefix == "/" and (store.root / ARCHIVE_MEMORY).is_file():
                    data = (store.root / ARCHIVE_MEMORY).read_bytes()
                    _write_bytes(archive, ARCHIVE_MEMORY, data, files)
                    memory_included = True
                library = _read_json(store.manifest_path) or {}
                manifest = {
                    "format": ARCHIVE_FORMAT,
                    "format_version": ARCHIVE_FORMAT_VERSION,
                    "schema": SCHEMA_VERSION,
                    "library_id": store.library_id,
                    "library_created_at": str(library.get("created_at") or ""),
                    "exported_at": utc_now_iso(),
                    "path_prefix": prefix,
                    "include_trash": include_trash,
                    "exclude_confidential": exclude_confidential,
                    "documents": report["documents"],
                    "files": files,
                }
                archive.writestr(
                    ARCHIVE_MANIFEST, json.dumps(manifest, indent=2, ensure_ascii=False)
                )
            os.replace(partial, target)
        finally:
            if partial.exists():
                partial.unlink()
    return {
        "path": str(target),
        "library_id": store.library_id,
        "path_prefix": prefix,
        "files": len(files),
        "bytes": target.stat().st_size,
        "memory": memory_included,
        **report,
    }


def _archive_target(store: LibraryStore, target: Path, prefix: str) -> Path:
    if target.is_dir() or target.suffix.lower() != ARCHIVE_SUFFIX:
        target.mkdir(parents=True, exist_ok=True)
        stem = "library" if prefix == "/" else "library-" + prefix.strip("/").replace("/", "-")
        target = target / f"{stem}-{utc_now_iso()[:10]}{ARCHIVE_SUFFIX}"
    else:
        target.parent.mkdir(parents=True, exist_ok=True)
    if _is_within(target.resolve(), store.root):
        raise LibraryError("An archive cannot be written inside the library.")
    return _unique(target)


def _export_document(
    store: LibraryStore,
    archive: zipfile.ZipFile,
    document: Document,
    files: dict[str, dict[str, Any]],
    report: dict[str, Any],
) -> None:
    folder = store._folder(document)
    copy = Document.from_dict(document.to_dict())
    payloads: list[tuple[str, Any]] = []
    for version in copy.versions:
        for stored in version.stored_files():
            names = [stored.file] + ([stored.text] if stored.text else [])
            if any(not _FILE_NAME.match(name) for name in names):
                report["skipped"].append(
                    {"doc_id": document.doc_id, "reason": f"unexpected file name {stored.file}"}
                )
                return
            if not (folder / stored.file).is_file():
                report["skipped"].append(
                    {"doc_id": document.doc_id, "reason": f"{stored.file} is missing"}
                )
                return
            if stored.text and not (folder / stored.text).is_file():
                stored.text = None
                report["text_missing"] += 1
            payloads.append((version.version, stored))
    base = f"docs/{document.doc_id}/"
    for number, stored in payloads:
        digest = _write_file(archive, base + stored.file, folder / stored.file, files)
        if digest != stored.sha256:
            report["modified"].append(
                {"doc_id": document.doc_id, "version": number, "file": stored.file}
            )
        if stored.text:
            _write_file(archive, base + stored.text, folder / stored.text, files)
    meta = json.dumps(copy.to_dict(), indent=2, ensure_ascii=False).encode("utf-8")
    _write_bytes(archive, base + "meta.json", meta, files)
    report["documents"] += 1
    if document.status == "trashed":
        report["trashed"] += 1
    if document.sensitivity == "confidential":
        report["confidential"] += 1


def _write_file(
    archive: zipfile.ZipFile, name: str, source: Path, files: dict[str, dict[str, Any]]
) -> str:
    digest = hashlib.sha256()
    size = 0
    with source.open("rb") as handle, archive.open(name, "w", force_zip64=True) as out:
        for chunk in iter(lambda: handle.read(_CHUNK), b""):
            digest.update(chunk)
            size += len(chunk)
            out.write(chunk)
    files[name] = {"sha256": digest.hexdigest(), "bytes": size}
    return digest.hexdigest()


def _write_bytes(
    archive: zipfile.ZipFile, name: str, data: bytes, files: dict[str, dict[str, Any]]
) -> None:
    archive.writestr(name, data)
    files[name] = {"sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data)}


# -- import ---------------------------------------------------------------------


@dataclass(slots=True)
class _Incoming:
    """One document read from an archive, with its planned place in the library."""

    document: Document
    entries: dict[str, str]  # file name inside the folder -> zip entry name
    payload_hashes: dict[str, str] = field(default_factory=dict)
    source_id: str = ""
    new_id: str = ""
    duplicate_of: str = ""
    renamed_from: str = ""
    modified: list[str] = field(default_factory=list)


def import_archive(
    store: LibraryStore,
    memory: LibraryMemory | None,
    source: Path,
    *,
    mode: str = "merge",
    under: str | None = None,
    dry_run: bool = False,
    session_id: str | None = None,
    max_bytes: int = DEFAULT_ARCHIVE_MAX_BYTES,
    max_files: int = DEFAULT_ARCHIVE_MAX_FILES,
) -> dict[str, Any]:
    """Validate an archive, plan where each document goes, and (unless dry) load it."""

    mode = normalize_choice(mode, IMPORT_MODES, "Import mode")
    base = normalize_prefix(under) if under else "/"
    if mode == "restore" and base != "/":
        raise LibraryError("A restore keeps the archive's paths; 'under' is for a merge.")
    path = Path(source).expanduser().resolve()
    if not path.is_file():
        raise LibraryError(f"No archive at {path}.")
    if _is_within(path, store.root):
        raise LibraryError("Import an archive from outside the library folder.")
    try:
        archive = zipfile.ZipFile(path)
    except (zipfile.BadZipFile, OSError) as exc:
        raise LibraryError(f"{path.name} is not a readable archive: {exc}") from exc
    with archive:
        manifest, infos = _check_archive(archive, max_bytes=max_bytes, max_files=max_files)
        incoming, rejected = _read_documents(archive, manifest, infos)
        for item in incoming:
            for entry in item.entries.values():
                _stream_entry(archive, infos[entry], manifest, None)
        memory_payload = None
        if ARCHIVE_MEMORY in infos:
            memory_payload = json.loads(_read_entry(archive, infos[ARCHIVE_MEMORY], manifest))
        with store._lock:
            if not dry_run:
                store._require_lease(session_id)
            store._refresh_if_changed()
            if mode == "restore" and store._documents:
                raise LibraryError(
                    f"A restore needs an empty library; this one has "
                    f"{len(store._documents)} documents. Use merge, or restore into "
                    "a fresh workspace."
                )
            dropped = _plan(store, incoming, base, manifest)
            report = _report(manifest, mode, base, incoming, rejected, dropped)
            if dry_run:
                report["dry_run"] = True
                return report
            try:
                for item in incoming:
                    if not item.duplicate_of:
                        _load(store, archive, manifest, infos, item)
            finally:
                # Whatever landed is complete (meta written last); publish it.
                store._save_catalog()
            if mode == "restore":
                store.library_id = str(manifest.get("library_id") or store.library_id)
                _write_json(
                    store.manifest_path,
                    {
                        "schema": SCHEMA_VERSION,
                        "library_id": store.library_id,
                        "created_at": str(manifest.get("library_created_at") or utc_now_iso()),
                        "restored_at": utc_now_iso(),
                    },
                )
                report["library_id"] = store.library_id
            if memory is not None and memory_payload is not None:
                report["memory"] = memory.absorb(memory_payload, replace=mode == "restore")
    return report


def _check_archive(
    archive: zipfile.ZipFile, *, max_bytes: int, max_files: int
) -> tuple[dict[str, Any], dict[str, zipfile.ZipInfo]]:
    """Check names, sizes, and the manifest before anything is read for real."""

    infos: dict[str, zipfile.ZipInfo] = {}
    total = 0
    for info in archive.infolist():
        name = info.filename
        if info.is_dir():
            continue
        if info.flag_bits & 0x1:
            raise LibraryError(f"{name} is encrypted; archives are never encrypted.")
        if name != ARCHIVE_MANIFEST and name != ARCHIVE_MEMORY:
            match = _ENTRY.match(name)
            if match is None or not (
                match.group(2) == "meta.json" or _FILE_NAME.match(match.group(2))
            ):
                raise LibraryError(f"Unexpected entry '{name}'; this is not a library archive.")
        if name in infos:
            raise LibraryError(f"The archive holds '{name}' twice.")
        infos[name] = info
        total += info.file_size
    if len(infos) > max_files:
        raise LibraryError(f"The archive has {len(infos)} files, over the limit of {max_files}.")
    if total > max_bytes:
        raise LibraryError(f"The archive unpacks to {total} bytes, over the limit of {max_bytes}.")
    if ARCHIVE_MANIFEST not in infos:
        raise LibraryError("The archive has no archive.json; this is not a library archive.")
    if infos[ARCHIVE_MANIFEST].file_size > _MAX_JSON_BYTES:
        raise LibraryError("archive.json is too large.")
    try:
        manifest = json.loads(archive.read(ARCHIVE_MANIFEST))
    except (ValueError, UnicodeDecodeError) as exc:
        raise LibraryError(f"archive.json is not valid JSON: {exc}") from exc
    if not isinstance(manifest, dict) or manifest.get("format") != ARCHIVE_FORMAT:
        raise LibraryError("archive.json does not describe a library archive.")
    version = manifest.get("format_version")
    if not isinstance(version, int) or version < 1 or version > ARCHIVE_FORMAT_VERSION:
        raise LibraryError(
            f"Archive format version {version!r} is not supported; this AIIX reads "
            f"version {ARCHIVE_FORMAT_VERSION}. Upgrade AIIX to import it."
        )
    if manifest.get("schema") != SCHEMA_VERSION:
        raise LibraryError(f"Archive document schema {manifest.get('schema')!r} is not supported.")
    files = manifest.get("files")
    if not isinstance(files, dict):
        raise LibraryError("archive.json lists no files.")
    listed = set(files)
    present = set(infos) - {ARCHIVE_MANIFEST}
    if listed != present:
        extra = sorted(present - listed)[:3]
        missing = sorted(listed - present)[:3]
        raise LibraryError(
            "The archive does not match its manifest"
            + (f"; unlisted: {', '.join(extra)}" if extra else "")
            + (f"; missing: {', '.join(missing)}" if missing else "")
            + "."
        )
    for name in listed:
        record = files[name]
        if (
            not isinstance(record, dict)
            or not isinstance(record.get("bytes"), int)
            or not re.fullmatch(r"[0-9a-f]{64}", str(record.get("sha256") or ""))
        ):
            raise LibraryError(f"archive.json has no valid hash and size for {name}.")
        if record["bytes"] != infos[name].file_size:
            raise LibraryError(f"{name} does not have the size archive.json records.")
    return manifest, infos


def _read_entry(
    archive: zipfile.ZipFile, info: zipfile.ZipInfo, manifest: dict[str, Any]
) -> bytes:
    """Read a small entry whole and check it against the manifest."""

    if info.file_size > _MAX_JSON_BYTES:
        raise LibraryError(f"{info.filename} is too large.")
    data = archive.read(info)
    record = manifest["files"][info.filename]
    if len(data) != record["bytes"] or hashlib.sha256(data).hexdigest() != record["sha256"]:
        raise ArchiveDamaged(f"{info.filename} is damaged: it does not match archive.json.")
    return data


def _stream_entry(
    archive: zipfile.ZipFile,
    info: zipfile.ZipInfo,
    manifest: dict[str, Any],
    target: Path | None,
) -> None:
    """Hash one entry (copying it to `target` when given) and check the manifest.

    Reads at most the recorded size plus one chunk, so a lying header cannot make
    it unpack more than the manifest admitted.
    """

    record = manifest["files"][info.filename]
    digest = hashlib.sha256()
    size = 0
    try:
        with archive.open(info) as source:
            out = target.open("xb") if target is not None else None
            try:
                for chunk in iter(lambda: source.read(_CHUNK), b""):
                    size += len(chunk)
                    if size > record["bytes"]:
                        break
                    digest.update(chunk)
                    if out is not None:
                        out.write(chunk)
            finally:
                if out is not None:
                    out.close()
    except (zipfile.BadZipFile, OSError, EOFError) as exc:
        if isinstance(exc, FileExistsError):
            raise
        raise ArchiveDamaged(f"{info.filename} is damaged: {exc}") from exc
    if size != record["bytes"] or digest.hexdigest() != record["sha256"]:
        raise ArchiveDamaged(f"{info.filename} is damaged: it does not match archive.json.")


def _read_documents(
    archive: zipfile.ZipFile,
    manifest: dict[str, Any],
    infos: dict[str, zipfile.ZipInfo],
) -> tuple[list[_Incoming], list[dict[str, str]]]:
    folders: dict[str, dict[str, str]] = {}
    for name in infos:
        match = _ENTRY.match(name)
        if match:
            folders.setdefault(match.group(1), {})[match.group(2)] = name
    incoming: list[_Incoming] = []
    rejected: list[dict[str, str]] = []
    for doc_id, entries in sorted(folders.items()):
        if "meta.json" not in entries:
            raise LibraryError(f"docs/{doc_id}/ has no meta.json.")
        try:
            raw = json.loads(_read_entry(archive, infos[entries["meta.json"]], manifest))
            item = _match_files(_checked_document(raw, doc_id), entries, manifest)
        except ArchiveDamaged:
            raise
        except LibraryError as exc:
            rejected.append({"doc_id": doc_id, "reason": str(exc)})
            continue
        except (ValueError, KeyError, TypeError, UnicodeDecodeError) as exc:
            rejected.append({"doc_id": doc_id, "reason": f"unreadable meta.json: {exc}"})
            continue
        incoming.append(item)
    return incoming, rejected


def _match_files(
    document: Document, entries: dict[str, str], manifest: dict[str, Any]
) -> _Incoming:
    """Pair every file a meta.json lists with its archive entry, and nothing else."""

    item = _Incoming(document=document, entries={}, source_id=document.doc_id)
    for version in document.versions:
        for stored in version.stored_files():
            for name in [stored.file] + ([stored.text] if stored.text else []):
                if name not in entries:
                    raise LibraryError(f"{name} is listed but not in the archive")
                item.entries[name] = entries[name]
            digest = manifest["files"][entries[stored.file]]["sha256"]
            item.payload_hashes[stored.file] = digest
            if digest != stored.sha256:
                # The source library's copy was already modified; carry the flag.
                stored.integrity = "modified"
                item.modified.append(stored.file)
    unlisted = set(entries) - set(item.entries) - {"meta.json"}
    if unlisted:
        raise LibraryError(
            "its folder holds files meta.json does not list: " + ", ".join(sorted(unlisted)[:3])
        )
    return item


def _checked_document(raw: object, doc_id: str) -> Document:
    """Parse a meta.json and hold it to the same rules as a filing."""

    if not isinstance(raw, dict):
        raise LibraryError("meta.json is not an object")
    document = Document.from_dict(raw)
    if document.doc_id != doc_id:
        raise LibraryError(f"meta.json names {document.doc_id}")
    document.title = normalize_title(document.title)
    document.path = normalize_path(document.path)
    document.kind = normalize_kind(document.kind)
    document.tags = normalize_tags(document.tags)
    document.summary = normalize_summary(document.summary)
    _refuse_secret(document.summary, "summary")
    document.relations = [Relation.parse(item.to_dict()) for item in document.relations]
    if not document.versions:
        raise LibraryError("it has no versions")
    numbers = [version.version for version in document.versions]
    if len(set(numbers)) != len(numbers) or document.current_version not in numbers:
        raise LibraryError("its version numbers are inconsistent")
    names: set[str] = set()
    for version in document.versions:
        for stored in version.stored_files():
            for name in [stored.file] + ([stored.text] if stored.text else []):
                if not _FILE_NAME.match(name) or name in names:
                    raise LibraryError(f"file name '{name}' is not one the library writes")
                names.add(name)
            if not re.fullmatch(r"[0-9a-f]{64}", stored.sha256) or stored.bytes < 0:
                raise LibraryError(f"{stored.file} has no valid hash")
    return document


def _filed_payloads(
    store: LibraryStore, incoming: list[_Incoming], manifest: dict[str, Any]
) -> dict[str, str]:
    """Find local copies by their actual bytes, reading only candidate sizes."""

    wanted: dict[int, set[str]] = {}
    for item in incoming:
        for name, digest in item.payload_hashes.items():
            size = manifest["files"][item.entries[name]]["bytes"]
            wanted.setdefault(size, set()).add(digest)
    found: dict[str, str] = {}
    for document in store._documents.values():
        for version in document.versions:
            for stored in version.stored_files():
                if not wanted:
                    return found
                path = store._folder(document) / stored.file
                try:
                    size = path.stat().st_size
                    if size not in wanted:
                        continue
                    digest = _sha256(path)
                except FileNotFoundError:
                    continue
                if digest in wanted[size]:
                    found[digest] = document.doc_id
                    wanted[size].remove(digest)
                    if not wanted[size]:
                        del wanted[size]
    return found


def _plan(
    store: LibraryStore, incoming: list[_Incoming], base: str, manifest: dict[str, Any]
) -> list[dict[str, str]]:
    """Choose each document's id and path; return the relations that must be dropped."""

    used_ids = set(store._documents)
    taken_paths = {
        item.path for item in store._documents.values() if item.status != "trashed"
    }
    mapping: dict[str, str] = {}
    filed = _filed_payloads(store, incoming, manifest)
    for item in incoming:
        document = item.document
        if all(digest in filed for digest in item.payload_hashes.values()):
            item.duplicate_of = filed[item.payload_hashes[document.version().file]]
            mapping[item.source_id] = item.duplicate_of
            continue
        new_id = document.doc_id
        if new_id in used_ids:
            new_id = store._unused_doc_id()
            while new_id in used_ids:
                new_id = store._unused_doc_id()
        used_ids.add(new_id)
        item.new_id = new_id
        mapping[item.source_id] = new_id
        path = document.path if base == "/" else normalize_path(base + document.path)
        if document.status != "trashed":
            if path in taken_paths:
                item.renamed_from = path
                counter = 1
                while f"{path}-imported{'' if counter == 1 else f'-{counter}'}" in taken_paths:
                    counter += 1
                path = f"{path}-imported{'' if counter == 1 else f'-{counter}'}"
            taken_paths.add(path)
        document.path = path
    dropped: list[dict[str, str]] = []
    for item in incoming:
        if item.duplicate_of:
            continue
        kept = []
        for relation in item.document.relations:
            target = mapping.get(relation.doc_id)
            if target is None or target == item.new_id:
                dropped.append(
                    {"doc_id": item.new_id, "type": relation.type, "to": relation.doc_id}
                )
                continue
            if all(existing.doc_id != target or existing.type != relation.type for existing in kept):
                kept.append(Relation(type=relation.type, doc_id=target))
        item.document.relations = kept
        item.document.doc_id = item.new_id
    return dropped


def _load(
    store: LibraryStore,
    archive: zipfile.ZipFile,
    manifest: dict[str, Any],
    infos: dict[str, zipfile.ZipInfo],
    item: _Incoming,
) -> None:
    """Unpack one document into staging, move the folder in, then write meta last."""

    document = item.document
    stage = store._new_stage()
    try:
        for name, entry in item.entries.items():
            _stream_entry(archive, infos[entry], manifest, stage / name)
        folder = store._folder(document)
        if folder.exists():
            raise LibraryError(f"{folder.name} already exists in the library.")
        folder.parent.mkdir(parents=True, exist_ok=True)
        os.replace(stage, folder)
    except BaseException:
        _remove(stage)
        raise
    _write_json(folder / "meta.json", document.to_dict())
    store._documents[document.doc_id] = document
    store._index_document(document)


def _report(
    manifest: dict[str, Any],
    mode: str,
    base: str,
    incoming: list[_Incoming],
    rejected: list[dict[str, str]],
    dropped: list[dict[str, str]],
) -> dict[str, Any]:
    loaded = [item for item in incoming if not item.duplicate_of]
    return {
        "mode": mode,
        "under": base,
        "source_library_id": manifest.get("library_id"),
        "exported_at": manifest.get("exported_at"),
        "path_prefix": manifest.get("path_prefix"),
        "imported": len(loaded),
        "imported_trashed": sum(1 for item in loaded if item.document.status == "trashed"),
        "confidential": sum(1 for item in loaded if item.document.sensitivity == "confidential"),
        "duplicates": [
            {"doc_id": item.source_id, "duplicate_of": item.duplicate_of}
            for item in incoming
            if item.duplicate_of
        ],
        "rekeyed": [
            {"from": item.source_id, "to": item.new_id}
            for item in loaded
            if item.new_id != item.source_id
        ],
        "renamed": [
            {"from": item.renamed_from, "to": item.document.path}
            for item in loaded
            if item.renamed_from
        ],
        "modified": [
            {"doc_id": item.new_id, "files": item.modified} for item in loaded if item.modified
        ],
        "rejected": rejected,
        "relations_dropped": dropped,
    }
