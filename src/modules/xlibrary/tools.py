"""xlibrary tool definitions and handlers.

Every tool is in the `module.xlibrary` group, so only areas that list it (the
`xlibrary` librarian area) are offered them; the orchestrator re-checks that group
against the caller's persisted area. Read tools and `xlibrary_verify` are also
direct user commands. Reads run in parallel; writes share one concurrency class.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable

from aiix.modules import ToolAudience, ToolConfirmationRequest
from aiix.runtime.tool_registry import ToolDefinition, ToolExecutionContext, ToolResult

from .model import (
    RELATION_TYPES,
    SENSITIVITIES,
    SOURCE_KINDS,
    STATUSES,
    LibraryError,
)
from .store import DEFAULT_READ_LIMIT, MAX_READ_LIMIT, LibraryStore

if TYPE_CHECKING:
    from .desk import DeskManager
    from .memory import LibraryMemory

TOOL_GROUP = "module.xlibrary"
WRITE_CLASS = "xlibrary_write"

_RELATIONS_SCHEMA: dict[str, object] = {
    "type": "array",
    "items": {
        "type": "object",
        "properties": {
            "type": {"type": "string", "enum": list(RELATION_TYPES)},
            "doc_id": {"type": "string"},
        },
        "required": ["type", "doc_id"],
    },
}
_METADATA_PROPERTIES: dict[str, object] = {
    "title": {"type": "string", "description": "Human title, such as 'Resume - Acme backend role'."},
    "path": {
        "type": "string",
        "description": "Logical location, such as /career/resumes/acme-2026. Unique per document.",
    },
    "kind": {"type": "string", "description": "One word: resume, contract, report, invoice, ..."},
    "tags": {"type": "array", "items": {"type": "string"}},
    "summary": {
        "type": "string",
        "description": "Factual summary of what the document is and holds, at most 600 characters.",
    },
    "sensitivity": {"type": "string", "enum": list(SENSITIVITIES)},
    "relations": _RELATIONS_SCHEMA,
}
_SELECT_PROPERTIES: dict[str, object] = {
    "doc_id": {"type": "string"},
    "version": {"type": "integer", "description": "Defaults to the current version."},
    "rendition": {
        "type": "string",
        "description": "A rendition's extension or media type, such as pdf.",
    },
}


class LibraryTools:
    """Bind the store to standard AIIX tool handlers."""

    def __init__(
        self,
        store: LibraryStore,
        *,
        memory: "LibraryMemory | None" = None,
        desks: "DeskManager | None" = None,
    ) -> None:
        self.store = store
        self.memory = memory
        self.desks = desks

    def register(self, registrar: Any) -> None:
        reader = {ToolAudience.SUBAGENT, ToolAudience.DIRECT}
        librarian = {ToolAudience.SUBAGENT}

        def add(
            name: str,
            description: str,
            properties: dict[str, object],
            required: list[str],
            handler: Callable[[dict[str, Any], ToolExecutionContext], dict[str, Any]],
            *,
            audiences: set[ToolAudience],
            write: bool,
            defaults: dict[str, object] | None = None,
            confirmation: Callable[[ToolConfirmationRequest], str | None] | None = None,
        ) -> None:
            registrar.add_tool(
                ToolDefinition(
                    name=name,
                    description=description,
                    input_schema={
                        "type": "object",
                        "properties": properties,
                        "required": required,
                    },
                    argument_defaults=dict(defaults or {}),
                    concurrency_class=WRITE_CLASS if write else "parallel",
                    tool_group=TOOL_GROUP,
                ),
                _wrap(name, handler),
                audiences=audiences,
                confirmation=confirmation,
            )

        add(
            "xlibrary_search",
            "Search the library by words in titles, paths, tags, summaries, and text, "
            "plus meaning when an embedding provider is configured (see `semantic` in "
            "the result; each hit's `match` is lexical, semantic, or both). Returns "
            "ranked documents with summaries and short excerpts. An empty query lists "
            "documents matching the filters.",
            {
                "query": {"type": "string"},
                "kind": {"type": "string"},
                "path_prefix": {"type": "string"},
                "tags": {"type": "array", "items": {"type": "string"}},
                "status": {
                    "type": "array",
                    "items": {"type": "string", "enum": list(STATUSES)},
                    "description": "Defaults to active and archived (archived ranks lower).",
                },
                "updated_after": {"type": "string", "description": "ISO timestamp."},
                "updated_before": {"type": "string", "description": "ISO timestamp."},
                "limit": {"type": "integer", "minimum": 1, "maximum": 50},
            },
            [],
            self.search,
            audiences=reader,
            write=False,
            defaults={"query": "", "limit": 10},
        )
        add(
            "xlibrary_tree",
            "Show the library's logical folders (with document counts) and documents "
            "under a path prefix.",
            {
                "path_prefix": {"type": "string"},
                "depth": {"type": "integer", "minimum": 1, "maximum": 6},
            },
            [],
            self.tree,
            audiences=reader,
            write=False,
            defaults={"path_prefix": "/", "depth": 2},
        )
        add(
            "xlibrary_get",
            "Return one document's full metadata: versions, renditions, relations, "
            "provenance, and integrity flags.",
            {"doc_id": {"type": "string"}},
            ["doc_id"],
            self.get,
            audiences=reader,
            write=False,
        )
        add(
            "xlibrary_read",
            "Read a window of a document version's extracted text.",
            {
                **_SELECT_PROPERTIES,
                "offset": {"type": "integer", "minimum": 0},
                "limit": {"type": "integer", "minimum": 1, "maximum": MAX_READ_LIMIT},
            },
            ["doc_id"],
            self.read,
            audiences=reader,
            write=False,
            defaults={"offset": 0, "limit": DEFAULT_READ_LIMIT},
        )
        add(
            "xlibrary_checkout",
            "Copy a document version (or rendition) onto your desk for shell work. The "
            "library copy is unaffected; file results back with xlibrary_import.",
            dict(_SELECT_PROPERTIES),
            ["doc_id"],
            self.checkout,
            audiences=librarian,
            write=False,
        )
        add(
            "xlibrary_import",
            "File existing files: each item becomes a new document, a new version of "
            "doc_id, or (as_rendition) a derived format of a version. Relative sources "
            "are resolved against your desk. Identical bytes already filed are reported "
            "as duplicates and not stored again unless allow_duplicate is set.",
            {
                "items": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "source": {"type": "string", "description": "File path."},
                            "doc_id": {"type": "string"},
                            "as_rendition": {"type": "boolean"},
                            "version": {"type": "integer"},
                            "source_kind": {"type": "string", "enum": list(SOURCE_KINDS)},
                            "note": {"type": "string"},
                            "allow_duplicate": {"type": "boolean"},
                            **_METADATA_PROPERTIES,
                        },
                        "required": ["source"],
                    },
                }
            },
            ["items"],
            self.import_items,
            audiences=librarian,
            write=True,
        )
        add(
            "xlibrary_write",
            "File text you wrote (markdown or plain) as a new document, or as a new "
            "version of doc_id.",
            {
                "content": {"type": "string"},
                "media_type": {"type": "string", "enum": ["text/markdown", "text/plain"]},
                "doc_id": {"type": "string"},
                "note": {"type": "string"},
                "allow_duplicate": {"type": "boolean"},
                **_METADATA_PROPERTIES,
            },
            ["content"],
            self.write,
            audiences=librarian,
            write=True,
            defaults={"media_type": "text/markdown"},
        )
        add(
            "xlibrary_update",
            "Change a document's metadata: rename or move (path), retitle, retag, "
            "resummarize, archive or restore (status), sensitivity, relations, or clear "
            "resolved integrity flags of versions.",
            {
                "doc_id": {"type": "string"},
                "status": {"type": "string", "enum": ["active", "archived"]},
                "clear_integrity": {"type": "array", "items": {"type": "integer"}},
                **_METADATA_PROPERTIES,
            },
            ["doc_id"],
            self.update,
            audiences=librarian,
            write=True,
        )
        add(
            "xlibrary_export",
            "Copy a document version (or rendition) out of the library, by default into "
            f"the session workspace's {self.store.export_dir} folder, and return its "
            "path. With path_prefix instead of doc_id, write one .zip of the current "
            "version of every live document under that prefix, laid out by library "
            "path, with a manifest.json. Never overwrites a file. A destination outside "
            "the session workspace asks the user first.",
            {
                **_SELECT_PROPERTIES,
                "path_prefix": {
                    "type": "string",
                    "description": "Bundle export: zip every live document under this path.",
                },
                "include_renditions": {
                    "type": "boolean",
                    "description": "Bundle export: also include each current version's renditions.",
                },
                "destination": {
                    "type": "string",
                    "description": "Folder or file path; relative to the session workspace.",
                },
            },
            [],
            self.export,
            audiences=librarian,
            write=True,
            confirmation=self.confirm_export,
        )
        add(
            "xlibrary_remove",
            "Move a document to the library trash. It can be restored with "
            "xlibrary_update(status='active').",
            {"doc_id": {"type": "string"}},
            ["doc_id"],
            self.remove,
            audiences=librarian,
            write=True,
        )
        add(
            "xlibrary_purge",
            "Permanently delete trashed documents. The user is always asked first.",
            {"doc_ids": {"type": "array", "items": {"type": "string"}}},
            ["doc_ids"],
            self.purge,
            audiences=librarian,
            write=True,
            confirmation=self.confirm_purge,
        )
        add(
            "xlibrary_verify",
            "Integrity check: compare stored files with the size (mode=size) or "
            "fingerprint (mode=hash) recorded when they were filed, flag mismatches, and "
            "report missing or unlisted files. Never repairs anything.",
            {
                "doc_id": {"type": "string"},
                "path_prefix": {"type": "string"},
                "mode": {"type": "string", "enum": ["size", "hash"]},
            },
            [],
            self.verify,
            audiences=reader,
            write=True,
            defaults={"mode": "size"},
        )
        if self.memory is not None:
            from .memory import MEMORY_CLASSES

            add(
                "xlibrary_memory_note",
                "Write one item of the library's own memory, which every later "
                "librarian sees. conventions: give `rule` (how the library is "
                "organized). preferences: give `text` (a filing instruction from the "
                "user). lessons: give `situation` and `lesson` (a problem with an "
                "identified cause). An item with the same rule, text, or situation "
                "replaces the old one; `remove` deletes it instead.",
                {
                    "memory_class": {"type": "string", "enum": list(MEMORY_CLASSES)},
                    "rule": {"type": "string"},
                    "text": {"type": "string"},
                    "situation": {"type": "string"},
                    "lesson": {"type": "string"},
                    "remove": {"type": "boolean"},
                },
                ["memory_class"],
                self.memory_note,
                audiences=librarian,
                write=True,
            )

    # -- handlers ---------------------------------------------------------------

    def search(self, arguments: dict[str, Any], context: ToolExecutionContext) -> dict[str, Any]:
        report = self.store.search_report(
            str(arguments.get("query") or ""),
            kind=_optional_str(arguments.get("kind")),
            path_prefix=str(arguments.get("path_prefix") or "/"),
            tags=_str_list(arguments.get("tags")),
            statuses=_str_list(arguments.get("status")) or None,
            updated_after=_optional_str(arguments.get("updated_after")),
            updated_before=_optional_str(arguments.get("updated_before")),
            limit=int(arguments.get("limit") or 10),
        )
        hits = report["hits"]
        return {"hits": hits, "count": len(hits), "semantic": report["semantic"]}

    def tree(self, arguments: dict[str, Any], context: ToolExecutionContext) -> dict[str, Any]:
        return self.store.tree(
            str(arguments.get("path_prefix") or "/"),
            int(arguments.get("depth") or 2),
        )

    def get(self, arguments: dict[str, Any], context: ToolExecutionContext) -> dict[str, Any]:
        return self.store.get(str(arguments.get("doc_id") or ""))

    def read(self, arguments: dict[str, Any], context: ToolExecutionContext) -> dict[str, Any]:
        return self.store.read(
            str(arguments.get("doc_id") or ""),
            version=_optional_int(arguments.get("version")),
            rendition=_optional_str(arguments.get("rendition")),
            offset=int(arguments.get("offset") or 0),
            limit=int(arguments.get("limit") or DEFAULT_READ_LIMIT),
            session_id=context.session_id,
        )

    def checkout(self, arguments: dict[str, Any], context: ToolExecutionContext) -> dict[str, Any]:
        if not context.workspace:
            raise LibraryError("Checkout needs an agent workspace (your desk).")
        return self.store.checkout(
            str(arguments.get("doc_id") or ""),
            Path(context.workspace),
            version=_optional_int(arguments.get("version")),
            rendition=_optional_str(arguments.get("rendition")),
        )

    def import_items(
        self, arguments: dict[str, Any], context: ToolExecutionContext
    ) -> dict[str, Any]:
        items = arguments.get("items")
        if not isinstance(items, list) or not items:
            raise LibraryError("Give at least one item to import.")
        if len(items) > self.store.max_import_files:
            raise LibraryError(
                f"At most {self.store.max_import_files} files per call; split the batch."
            )
        results: list[dict[str, Any]] = []
        for index, item in enumerate(items):
            if not isinstance(item, dict) or not str(item.get("source") or "").strip():
                results.append({"index": index, "status": "failed", "error": "Missing source."})
                continue
            try:
                source = _resolve(str(item["source"]), context.workspace)
                if self.desks is not None:
                    self.desks.require_import_room(source)
                outcome = self.store.import_file(
                    source,
                    session_id=context.session_id,
                    fields=_metadata(item),
                    doc_id=_optional_str(item.get("doc_id")),
                    as_rendition=bool(item.get("as_rendition")),
                    version=_optional_int(item.get("version")),
                    source_kind=_optional_str(item.get("source_kind")),
                    note=str(item.get("note") or ""),
                    allow_duplicate=bool(item.get("allow_duplicate")),
                )
            except LibraryError as exc:
                results.append(
                    {"index": index, "source": item["source"], "status": "failed", "error": str(exc)}
                )
                continue
            results.append({"index": index, "source": item["source"], **outcome})
        failed = sum(1 for item in results if item.get("status") == "failed")
        return {"results": results, "failed": failed, "_success": failed < len(results)}

    def write(self, arguments: dict[str, Any], context: ToolExecutionContext) -> dict[str, Any]:
        return self.store.write_text(
            str(arguments.get("content") or ""),
            media_type=str(arguments.get("media_type") or "text/markdown"),
            session_id=context.session_id,
            fields=_metadata(arguments),
            doc_id=_optional_str(arguments.get("doc_id")),
            note=str(arguments.get("note") or ""),
            allow_duplicate=bool(arguments.get("allow_duplicate")),
        )

    def update(self, arguments: dict[str, Any], context: ToolExecutionContext) -> dict[str, Any]:
        changes = _metadata(arguments)
        if arguments.get("status") is not None:
            changes["status"] = arguments["status"]
        if arguments.get("clear_integrity"):
            changes["clear_integrity"] = [int(item) for item in arguments["clear_integrity"]]
        if not changes:
            raise LibraryError("Name at least one change.")
        return self.store.update(
            str(arguments.get("doc_id") or ""), changes, session_id=context.session_id
        )

    def export(self, arguments: dict[str, Any], context: ToolExecutionContext) -> dict[str, Any]:
        base = context.session_workspace or context.workspace
        if not base:
            raise LibraryError("Export needs the session workspace.")
        doc_id = str(arguments.get("doc_id") or "").strip()
        prefix = str(arguments.get("path_prefix") or "").strip()
        if bool(doc_id) == bool(prefix):
            raise LibraryError("Export takes either doc_id (one file) or path_prefix (a zip).")
        target = self._export_target(arguments.get("destination"), base)
        if prefix:
            return self.store.export_bundle(
                prefix,
                target,
                include_renditions=bool(arguments.get("include_renditions")),
            )
        return self.store.export(
            doc_id,
            target,
            version=_optional_int(arguments.get("version")),
            rendition=_optional_str(arguments.get("rendition")),
        )

    def remove(self, arguments: dict[str, Any], context: ToolExecutionContext) -> dict[str, Any]:
        return self.store.remove(str(arguments.get("doc_id") or ""), session_id=context.session_id)

    def purge(self, arguments: dict[str, Any], context: ToolExecutionContext) -> dict[str, Any]:
        return self.store.purge(_str_list(arguments.get("doc_ids")), session_id=context.session_id)

    def verify(self, arguments: dict[str, Any], context: ToolExecutionContext) -> dict[str, Any]:
        cancellation = context.cancellation
        return self.store.verify(
            doc_id=_optional_str(arguments.get("doc_id")),
            path_prefix=_optional_str(arguments.get("path_prefix")),
            mode=str(arguments.get("mode") or "size"),
            session_id=context.session_id,
            cancelled=(cancellation.is_cancelled if cancellation is not None else None),
        )

    def memory_note(
        self, arguments: dict[str, Any], context: ToolExecutionContext
    ) -> dict[str, Any]:
        assert self.memory is not None
        fields = {
            key: arguments[key]
            for key in ("rule", "text", "situation", "lesson")
            if arguments.get(key) is not None
        }
        return self.memory.note(
            str(arguments.get("memory_class") or ""),
            fields,
            session_id=context.session_id,
            remove=bool(arguments.get("remove")),
        )

    # -- confirmation hooks -----------------------------------------------------

    def _export_target(self, destination: object, base: str) -> Path:
        base_path = Path(base)
        text = str(destination or "").strip()
        if not text:
            return base_path / self.store.export_dir
        target = Path(text).expanduser()
        return target if target.is_absolute() else base_path / target

    def confirm_export(self, request: ToolConfirmationRequest) -> str | None:
        if not request.session_workspace:
            return "export a library document"
        target = self._export_target(
            request.arguments.get("destination"), request.session_workspace
        ).resolve()
        workspace = Path(request.session_workspace).resolve()
        if target == workspace or workspace in target.parents:
            return None
        return f"export a library document outside the session workspace, to {target}"

    def confirm_purge(self, request: ToolConfirmationRequest) -> str:
        ids = _str_list(request.arguments.get("doc_ids"))
        try:
            described = self.store.trashed(ids)
        except LibraryError:
            described = []
        titles = ", ".join(f"'{item['title']}' ({item['doc_id']})" for item in described)
        return "permanently delete " + (titles or ", ".join(ids) or "trashed documents") + (
            "; this cannot be undone"
        )


def _wrap(
    name: str,
    handler: Callable[[dict[str, Any], ToolExecutionContext], dict[str, Any]],
) -> Callable[[dict[str, object], ToolExecutionContext], ToolResult]:
    def run(arguments: dict[str, object], context: ToolExecutionContext) -> ToolResult:
        try:
            output = handler(dict(arguments), context)
        except LibraryError as exc:
            return ToolResult(tool_name=name, success=False, error=str(exc))
        success = bool(output.pop("_success", True))
        return ToolResult(
            tool_name=name,
            success=success,
            output=output,
            error=None if success else "No item was filed; see results.",
        )

    return run


def _metadata(payload: dict[str, Any]) -> dict[str, Any]:
    return {
        key: payload[key]
        for key in ("title", "path", "kind", "tags", "summary", "sensitivity", "relations")
        if payload.get(key) is not None
    }


def _resolve(source: str, workspace: str | None) -> Path:
    path = Path(source).expanduser()
    if not path.is_absolute() and workspace:
        path = Path(workspace) / path
    return path


def _optional_str(value: object) -> str | None:
    text = str(value).strip() if value is not None else ""
    return text or None


def _optional_int(value: object) -> int | None:
    if value is None or value == "":
        return None
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError) as exc:
        raise LibraryError(f"'{value}' is not a version number.") from exc


def _str_list(value: object) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    if not isinstance(value, (list, tuple)):
        raise LibraryError("Expected a list of strings.")
    return [str(item) for item in value if str(item).strip()]
