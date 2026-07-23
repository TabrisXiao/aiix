"""Shared frontend core for aiix interfaces.

The interface-protocol layer is the common core beneath every aiix frontend. It
launches and talks to the backend's always-on `ApplicationCore` and exposes a
small action + I/O API. A frontend adds only presentation on top: the CLI renders
it as plain text, and a TUI (future) renders it as widgets.

All of the protocol's output goes onto an `InterfaceIO` output queue, and all input
is read from its input queue — so a frontend drains outputs and feeds inputs
without the protocol printing or reading the terminal directly.
"""

from __future__ import annotations

from aiix_interface.commands import (
    CommandContext,
    InterfaceResponse,
    InternalCommand,
)
from aiix_interface.config import InterfaceConfig
from aiix_interface.io import InterfaceIO, IOMessage
from aiix_interface.protocol import (
    InterfaceError,
    InterfaceProtocol,
)
from aiix_interface.secrets import (
    InMemorySecretStore,
    MacOSKeychainStore,
    SecretStore,
    SecretStoreError,
    WindowsCredentialStore,
    resolve_secret_store,
)

__all__ = [
    "InterfaceConfig",
    "InterfaceError",
    "InterfaceIO",
    "IOMessage",
    "InterfaceProtocol",
    "InterfaceResponse",
    "CommandContext",
    "InternalCommand",
    "SecretStore",
    "SecretStoreError",
    "InMemorySecretStore",
    "WindowsCredentialStore",
    "MacOSKeychainStore",
    "resolve_secret_store",
]
