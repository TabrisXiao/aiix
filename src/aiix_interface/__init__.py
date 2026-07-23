"""Frontend-side helpers for aiix interfaces.

With the orchestration layer now in-process (see docs/interface-protocol.md), the
former transport/correlation client (`InterfaceProtocol`) is gone. What remains is
the presentation-adjacent toolkit a frontend needs:

- `GatewayClient` — turns frontend intent into gateway contract requests on the
  shared `EventBus`, and exposes the small surface the CLI and command handlers
  use. It is the thin seam that replaced `InterfaceProtocol`.
- `InterfaceConfig` — resolved settings and the `.aiix` workspace.
- input classification, the `/command` registry, and `!terminal` execution
  (`commands`), plus the `InterfaceResponse` render contract.
- the persistent OS credential vault (`secrets`).

`EventBus`, the typed `Event` contract, and the frontend-local `RenderNotice` are
owned by the orchestration layer and re-exported here for frontend convenience.
"""

from __future__ import annotations

from aiix.orchestration.event_bus import EventBus, RenderNotice
from aiix.orchestration.event_contract import Event, EventType

from aiix_interface.commands import (
    CommandContext,
    InterfaceResponse,
    InternalCommand,
)
from aiix_interface.config import InterfaceConfig
from aiix_interface.gateway_client import GatewayClient, InterfaceError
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
    "EventBus",
    "RenderNotice",
    "Event",
    "EventType",
    "GatewayClient",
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
