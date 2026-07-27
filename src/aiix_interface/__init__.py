"""Frontend-side helpers for aiix interfaces.

With the orchestration layer now in-process (see docs/interface-protocol.md), this
package provides the presentation-neutral toolkit every frontend needs:

- `InterfaceProtocol` — parses plain language, shared `/commands`, and local
  `!terminal` commands.
- `GatewayClient` — turns protocol actions into typed backend contract requests
  on the shared `EventBus`.
- `InterfaceConfig` — resolved settings and the `.aiix` workspace.
- the command registry and `InterfaceResponse` render contract (`commands`).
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
from aiix_interface.protocol import (
    InputKind,
    InterfaceInputParser,
    InterfaceProtocol,
    ParsedInput,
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
    "EventBus",
    "RenderNotice",
    "Event",
    "EventType",
    "GatewayClient",
    "InterfaceProtocol",
    "InterfaceInputParser",
    "ParsedInput",
    "InputKind",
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
