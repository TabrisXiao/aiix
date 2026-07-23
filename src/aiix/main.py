"""Application entry point for the aiix prototype.

The backend is no longer a separate stdio subprocess: the orchestration layer runs
in-process with the frontend, sharing one `InterfaceIO` (see docs/spec.md §6.2 and
docs/interface-protocol.md). `python -m aiix.main` therefore launches the CLI
frontend, which wires and hosts the orchestrator itself.
"""

from __future__ import annotations

from aiix.cli import main as cli_main


def main() -> int:
    """Run the aiix CLI frontend over the in-process orchestration layer."""

    return cli_main()


if __name__ == "__main__":
    raise SystemExit(main())
