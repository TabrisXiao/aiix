"""Shared frontend core for aiix interfaces.

The interface-protocol layer is the common core beneath every aiix frontend. It
launches and talks to the backend's always-on `ApplicationCore` and exposes a
small action + observer API. A frontend adds only presentation on top: the CLI
renders it as plain text, and a TUI (future) renders it as widgets.
"""

from __future__ import annotations

from aiix_interface.config import InterfaceConfig
from aiix_interface.protocol import (
    InterfaceError,
    InterfaceObserver,
    InterfaceProtocol,
    NullObserver,
)

__all__ = [
    "InterfaceConfig",
    "InterfaceError",
    "InterfaceObserver",
    "InterfaceProtocol",
    "NullObserver",
]
