"""`aiix-xlibrary`: export a workspace's library to an archive, or import one.

    aiix-xlibrary export [DEST] [--prefix /work] [--include-trash] [--exclude-confidential]
    aiix-xlibrary import ARCHIVE [--mode merge|restore] [--under /imported] [--dry-run]

Moving a whole library is the user's decision, so this is a command line, not an
agent tool. It opens the library without the start-up sweep (a running AIIX may
have imports in flight). Exporting only reads. Importing needs the library's write
lease, so it waits for no one: while another AIIX process holds the lease, it
refuses and asks for that process to be closed. A running AIIX picks up imported
documents the next time it reads or writes the library.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from .archive import IMPORT_MODES, export_archive, import_archive
from .memory import LibraryMemory
from .model import LibraryError
from .store import LibraryStore

SESSION_LABEL = "aiix-xlibrary"


def build_parser() -> argparse.ArgumentParser:
    from aiix_interface.config import default_workspace

    parser = argparse.ArgumentParser(
        prog="aiix-xlibrary", description="Export or import an AIIX library archive."
    )
    parser.add_argument("--workspace", type=Path, default=default_workspace())
    commands = parser.add_subparsers(dest="command", required=True)

    export = commands.add_parser("export", help="Write the library to a new .xlib archive.")
    export.add_argument("destination", type=Path, nargs="?", default=Path.cwd())
    export.add_argument("--prefix", default="/", help="Export only this branch, e.g. /work.")
    export.add_argument("--include-trash", action="store_true")
    export.add_argument("--exclude-confidential", action="store_true")

    load = commands.add_parser("import", help="Load an .xlib archive into the library.")
    load.add_argument("archive", type=Path)
    load.add_argument("--mode", choices=IMPORT_MODES, default="merge")
    load.add_argument("--under", default=None, help="Merge below this path, e.g. /imported.")
    load.add_argument("--dry-run", action="store_true", help="Validate and plan only.")
    return parser


def library_settings(workspace: Path) -> tuple[Path, dict[str, Any], bool]:
    """Return the module data directory, its settings, and whether it is enabled."""

    from aiix.modules.manager import MODULE_DATA_DIRNAME
    from aiix.orchestration.workspace import Workspace, load_core_config

    resolved = workspace.expanduser().resolve()
    modules = load_core_config(Workspace(resolved)).get("modules") or {}
    item = modules.get("xlibrary") if isinstance(modules, dict) else None
    item = item if isinstance(item, dict) else {}
    settings = dict(item.get("settings")) if isinstance(item.get("settings"), dict) else {}
    # Archives never touch vectors; do not load an embedding provider for them.
    settings["embedding"] = None
    return resolved / MODULE_DATA_DIRNAME / "xlibrary", settings, bool(item.get("enabled"))


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        data_dir, settings, enabled = library_settings(args.workspace)
        store = LibraryStore(data_dir, settings)
        if args.command == "export" and not store.manifest_path.is_file():
            raise LibraryError(f"No library at {store.root}.")
        store.start(recover=False)
        try:
            if args.command == "export":
                result = export_archive(
                    store,
                    args.destination,
                    path_prefix=args.prefix,
                    include_trash=args.include_trash,
                    exclude_confidential=args.exclude_confidential,
                )
            else:
                try:
                    result = import_archive(
                        store,
                        LibraryMemory(store, settings),
                        args.archive,
                        mode=args.mode,
                        under=args.under,
                        dry_run=args.dry_run,
                        session_id=SESSION_LABEL,
                    )
                except LibraryError as exc:
                    if "another AIIX process" in str(exc):
                        raise LibraryError(
                            "Another AIIX process has the library open for writing. "
                            "Close it, then run the import again."
                        ) from exc
                    raise
        finally:
            store.stop()
    except (LibraryError, OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    result["library"] = str(store.root)
    if not enabled:
        result["note"] = "The xlibrary module is not enabled: aiix-module enable xlibrary"
    print(json.dumps(result, indent=2, ensure_ascii=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
