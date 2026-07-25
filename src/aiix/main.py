"""Compatibility entry point for the aiix prototype.

The native CLI frontend now lives in its own top-level package, `aiix_cli`, so the
backend package (`aiix`) no longer contains frontend code. This module remains only
as a thin launcher so `python -m aiix.main` and the `aiix` console script keep
working; new callers should prefer `python -m aiix_cli` (or `aiix-cli`).
"""

from __future__ import annotations

from aiix_cli.app import main as cli_main


def main() -> int:
    """Run the aiix CLI frontend over the in-process orchestration layer."""

    return cli_main()


if __name__ == "__main__":
    raise SystemExit(main())
