"""Application entry point for the aiix prototype backend."""

from __future__ import annotations

import argparse

from aiix.boundary.stdio_server import run_stdio_server


def main() -> int:
    """Run the selected backend interface for the prototype.

    The prototype only supports `stdio` right now because the UI contract
    is transport-agnostic and the user asked for a simple stdio backend first.
    """

    parser = argparse.ArgumentParser(description="aiix prototype backend")
    parser.add_argument(
        "--mode",
        default="stdio",
        choices=["stdio"],
        help="Select which boundary interface to run.",
    )
    args = parser.parse_args()

    if args.mode == "stdio":
        return run_stdio_server()

    # This branch should not be reachable because argparse constrains the input.
    raise ValueError(f"Unsupported mode: {args.mode}")


if __name__ == "__main__":
    raise SystemExit(main())
