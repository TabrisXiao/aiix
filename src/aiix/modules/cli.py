"""Command-line management for optional AIIX feature modules."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from aiix.modules.installer import ModuleInstaller
from aiix.modules.manager import ModuleError
from aiix_interface.config import default_workspace


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="aiix-module")
    parser.add_argument("--workspace", type=Path, default=default_workspace())
    commands = parser.add_subparsers(dest="command", required=True)

    install = commands.add_parser("install", help="Install a module directory.")
    install.add_argument("source", type=Path)
    install.add_argument("--upgrade", action="store_true")

    commands.add_parser("list", help="List official and installed modules.")
    inspect = commands.add_parser("inspect", help="Inspect a module source directory.")
    inspect.add_argument("source", type=Path)

    enable = commands.add_parser("enable", help="Enable an available module.")
    enable.add_argument("module_id")
    disable = commands.add_parser("disable", help="Disable a configured module.")
    disable.add_argument("module_id")

    uninstall = commands.add_parser("uninstall", help="Uninstall an external module.")
    uninstall.add_argument("module_id")
    uninstall.add_argument("--disable", action="store_true")
    uninstall.add_argument("--purge-data", action="store_true")
    commands.add_parser("doctor", help="Validate installed and enabled modules.")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    installer = ModuleInstaller(args.workspace)
    try:
        if args.command == "install":
            result = installer.install(args.source, upgrade=args.upgrade)
        elif args.command == "list":
            result = {"modules": installer.list()}
        elif args.command == "inspect":
            source = installer.inspect_source(args.source)
            result = {
                "id": source.module_id,
                "version": source.version,
                "module_api": source.module_api,
                "requires_aiix": source.requires_aiix,
                "entrypoint": source.entrypoint,
                "packaging": source.packaging,
            }
        elif args.command == "enable":
            result = installer.enable(args.module_id)
        elif args.command == "disable":
            result = installer.disable(args.module_id)
        elif args.command == "uninstall":
            result = installer.uninstall(
                args.module_id,
                disable=args.disable,
                purge_data=args.purge_data,
            )
        else:
            result = installer.doctor()
    except (ModuleError, OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2, ensure_ascii=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
