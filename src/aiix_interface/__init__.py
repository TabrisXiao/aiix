"""Frontend-side helpers for aiix interfaces.

With the orchestration layer now in-process (see docs/interface-protocol.md), this
package provides the presentation-neutral toolkit every frontend needs:

- `InterfaceProtocol` — parses plain language, shared `/commands`, and local
  `!terminal` commands.
- `GatewayClient` — turns protocol actions into typed addressed packages.
- `InterfaceConfig` — resolved settings and the `.aiix` workspace.
- the command registry and `InterfaceResponse` render contract (`commands`).
- the persistent OS credential vault (`secrets`).

- `InterfaceInbox` — this frontend's own receive queue, the far end of the port
  the orchestrator addresses it by, plus the `RenderNotice` chrome it carries.

`EventBus`, `PortPackage`, and endpoint contracts are owned by the orchestration
layer and re-exported here for frontend convenience.
"""

from __future__ import annotations

from aiix.orchestration.event_bus import EventBus
from aiix.orchestration.ports import InterfaceEndpoint, PortPackage

from aiix_interface.commands import (
    CommandContext,
    InterfaceResponse,
    InternalCommand,
)
from aiix_interface.config import InterfaceConfig
from aiix_interface.gateway_client import GatewayClient, InterfaceError
from aiix_interface.inbox import InterfaceInbox, RenderNotice
from aiix_interface.interaction import (
    InteractionOption,
    UserInteraction,
    confirmation_interaction,
)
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
    "InterfaceInbox",
    "RenderNotice",
    "PortPackage",
    "InterfaceEndpoint",
    "GatewayClient",
    "InterfaceProtocol",
    "InterfaceInputParser",
    "ParsedInput",
    "InputKind",
    "InteractionOption",
    "UserInteraction",
    "confirmation_interaction",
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
