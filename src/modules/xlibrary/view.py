"""Read-only snapshot of a library on disk, for the `/debug.xlibrary.show` viewer.

It reads the files the store writes (`library.json`, `library.lock`,
`catalog.json`, `memory.json`, `vectors.json`, desk `owner.json` files) without
starting a store, taking the write lease, or creating anything, so it is safe
beside a running librarian or another AIIX process. The catalog is a derived
index: a library whose catalog is missing or stale shows that, and the next store
start rebuilds it.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from .embedding import EmbeddingSettings
from .extract import OcrSettings, ocr_status
from .memory import CONVENTIONS, LESSONS, PREFERENCES
from .model import Document

DEFAULT_CAPACITIES = {CONVENTIONS: 40, PREFERENCES: 30, LESSONS: 50}
MEMORY_KEYS = {CONVENTIONS: ("rule",), PREFERENCES: ("text",), LESSONS: ("situation", "lesson")}


def library_root(data_dir: Path, settings: dict[str, Any]) -> Path:
    root = str(settings.get("root") or "").strip()
    return Path(root).expanduser().resolve() if root else Path(data_dir).resolve()


def build_library_view(data_dir: Path, settings: dict[str, Any] | None = None) -> dict[str, Any]:
    settings = dict(settings or {})
    data_dir = Path(data_dir).resolve()
    root = library_root(data_dir, settings)
    view: dict[str, Any] = {
        "location": str(root),
        "exists": (root / "library.json").is_file(),
        "library_id": "",
        "lease": None,
        "error": None,
        "warnings": [],
        "settings": {
            key: settings.get(key)
            for key in (
                "max_file_bytes",
                "max_import_files",
                "extract_max_chars",
                "extract_timeout_seconds",
                "export_dir",
                "desk_max_bytes",
                "bundle_max_files",
            )
            if key in settings
        },
        "capabilities": _capabilities(root, settings),
        "counts": {"documents": 0, "active": 0, "archived": 0, "trashed": 0},
        "folders": [],
        "documents": [],
        "desks": _desks(data_dir / "desk"),
        "staging": _count_children(root / "staging"),
        "orphans": _count_children(root / "trash" / "orphans"),
        "memory": _memory(root / "memory.json", settings.get("memory")),
    }
    manifest = _read_json(root / "library.json")
    if isinstance(manifest, dict):
        view["library_id"] = str(manifest.get("library_id") or "")
    view["lease"] = _lease(root / "library.lock")
    catalog = _read_json(root / "catalog.json")
    if catalog is None:
        if view["exists"]:
            view["warnings"].append("catalog.json is missing; the next store start rebuilds it.")
        return view
    if not isinstance(catalog, dict) or not isinstance(catalog.get("documents"), dict):
        view["error"] = "catalog.json is not a library catalog."
        return view
    documents: list[dict[str, Any]] = []
    folders: dict[str, int] = {}
    for doc_id, raw in sorted(catalog["documents"].items()):
        try:
            document = Document.from_dict(raw)
        except Exception as exc:  # noqa: BLE001
            view["warnings"].append(f"Unreadable catalog entry {doc_id}: {exc}")
            continue
        documents.append(_document(document, root))
        view["counts"][document.status] = view["counts"].get(document.status, 0) + 1
        if document.status == "trashed":
            continue
        view["counts"]["documents"] += 1
        parts = document.path.strip("/").split("/")
        for level in range(1, len(parts)):
            folder = "/" + "/".join(parts[:level])
            folders[folder] = folders.get(folder, 0) + 1
    view["documents"] = sorted(documents, key=lambda item: (item["status"] == "trashed", item["path"]))
    view["folders"] = [{"path": path, "documents": count} for path, count in sorted(folders.items())]
    on_disk = {
        item.name
        for base in (root / "docs", root / "trash")
        if base.is_dir()
        for item in base.iterdir()
        if item.is_dir() and item.name != "orphans"
    }
    listed = set(catalog["documents"])
    if on_disk - listed:
        view["warnings"].append(
            f"{len(on_disk - listed)} document folder(s) are not in catalog.json yet."
        )
    if listed - on_disk:
        view["warnings"].append(
            f"{len(listed - on_disk)} catalog entr(ies) have no document folder."
        )
    return view


def _document(document: Document, root: Path) -> dict[str, Any]:
    folder = root / ("trash" if document.status == "trashed" else "docs") / document.doc_id
    payload = document.summary_dict()
    payload.update(
        {
            "summary": document.summary,
            "created_at": document.created_at,
            "last_accessed_at": document.last_accessed_at,
            "trashed_at": document.trashed_at,
            "relations": [{"type": item.type, "doc_id": item.doc_id} for item in document.relations],
            "versions": [],
        }
    )
    for version in sorted(document.versions, key=lambda item: item.version, reverse=True):
        payload["versions"].append(
            {
                "version": version.version,
                "current": version.version == document.current_version,
                "source": dict(version.source),
                "files": [
                    {
                        "file": stored.file,
                        "media_type": stored.media_type,
                        "bytes": stored.bytes,
                        "sha256": stored.sha256,
                        "added_at": stored.added_at,
                        "text": bool(stored.text),
                        "integrity": stored.integrity,
                        "rendition": stored is not version,
                        "present": (folder / stored.file).is_file(),
                    }
                    for stored in version.stored_files()
                ],
            }
        )
    return payload


def _capabilities(root: Path, settings: dict[str, Any]) -> dict[str, Any]:
    capabilities: dict[str, Any] = {
        "pdf": _importable("pypdf"),
        "docx": _importable("docx"),
    }
    try:
        available, reason = ocr_status(OcrSettings.from_dict(settings.get("ocr")))
        capabilities["ocr"] = {"available": available, "reason": reason}
    except ValueError as exc:
        capabilities["ocr"] = {"available": False, "reason": str(exc)}
    try:
        embedding = EmbeddingSettings.from_dict(settings.get("embedding"))
        provider = embedding.provider
    except ValueError as exc:
        provider = f"(invalid: {exc})"
    vectors = _read_json(root / "vectors.json")
    capabilities["embedding"] = {
        "provider": provider,
        "model_id": vectors.get("model_id") if isinstance(vectors, dict) else None,
        "vectors": len(vectors.get("vectors") or {}) if isinstance(vectors, dict) else 0,
    }
    return capabilities


def _importable(name: str) -> bool:
    import importlib.util

    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError):
        return False


def _lease(path: Path) -> dict[str, Any] | None:
    from aiix.runtime.shell_job_store import process_exists

    payload = _read_json(path)
    if not isinstance(payload, dict):
        return None
    try:
        pid = int(payload["pid"])
    except (KeyError, TypeError, ValueError):
        return None
    alive = pid == os.getpid() or process_exists(pid)
    return {"pid": pid, "session_id": str(payload.get("session_id") or ""), "alive": alive}


def _desks(desk_root: Path) -> list[dict[str, Any]]:
    from aiix.runtime.shell_job_store import process_exists

    if not desk_root.is_dir():
        return []
    desks: list[dict[str, Any]] = []
    for desk in sorted(desk_root.iterdir()):
        if not desk.is_dir():
            continue
        owner = _read_json(desk / "owner.json")
        owner = owner if isinstance(owner, dict) else {}
        size = 0
        files = 0
        for item in desk.rglob("*"):
            if item.is_file() and not (item.parent == desk and item.name == "owner.json"):
                files += 1
                try:
                    size += item.stat().st_size
                except OSError:
                    pass
        pid = owner.get("pid")
        desks.append(
            {
                "runtime_id": desk.name,
                "owner": owner,
                "files": files,
                "bytes": size,
                "process_alive": isinstance(pid, int) and process_exists(pid),
            }
        )
    return desks


def _memory(path: Path, raw_settings: object) -> list[dict[str, Any]]:
    payload = _read_json(path)
    payload = payload if isinstance(payload, dict) else {}
    settings = raw_settings if isinstance(raw_settings, dict) else {}
    classes = []
    for name in (CONVENTIONS, PREFERENCES, LESSONS):
        configured = settings.get(name) if isinstance(settings.get(name), dict) else {}
        items = payload.get(name)
        classes.append(
            {
                "name": name,
                "capacity": configured.get("capacity", DEFAULT_CAPACITIES[name]),
                "key_fields": list(MEMORY_KEYS[name]),
                "items": [item for item in items if isinstance(item, dict)]
                if isinstance(items, list)
                else [],
            }
        )
    return classes


def _count_children(path: Path) -> int:
    try:
        return sum(1 for _ in path.iterdir())
    except OSError:
        return 0


def _read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
