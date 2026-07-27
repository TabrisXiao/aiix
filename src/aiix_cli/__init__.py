"""The native CLI frontend for aiix (presentation only).

A thin frontend over the in-process orchestration layer: it gives user input to
`aiix_interface.InterfaceProtocol` and renders the `EventBus` output plane. It
holds no parser, command system, agent, session, or transport logic — those live
in the backend (`aiix`) and shared frontend toolkit (`aiix_interface`).

- `renderer` — `CliRenderer`, the terminal presentation of contract events.
- `app`      — the session loop, argument parsing, and the `main` entry point.
"""

from __future__ import annotations

from aiix_cli.app import build_parser, main, run_cli
from aiix_cli.renderer import CliRenderer

__all__ = ["main", "run_cli", "build_parser", "CliRenderer"]
