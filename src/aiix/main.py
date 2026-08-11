"""Legacy module entry point for the aiix CLI frontend.

The native CLI frontend now lives in its own top-level package, `aiix_cli`, so the
backend package (`aiix`) no longer contains frontend code. This module remains as a
thin launcher so `python -m aiix.main` keeps working. Installed commands use
`aiix` for the Textual TUI and `aiixc` for this CLI.
"""

from __future__ import annotations

from aiix_cli.app import main as cli_main


def main() -> int:
    """Run the aiix CLI frontend over the in-process orchestration layer."""

    return cli_main()


if __name__ == "__main__":
    raise SystemExit(main())
