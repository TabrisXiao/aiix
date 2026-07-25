"""Enable ``python -m aiix_cli`` to launch the native CLI frontend."""

from __future__ import annotations

from aiix_cli.app import main

if __name__ == "__main__":
    raise SystemExit(main())
