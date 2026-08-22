"""The aiix orchestration layer.

The orchestration layer is the always-on communication center between a frontend
and the agent runtime. It hosts the session, run, memory, and secret services,
owns run concurrency and interruption, executes tools, and talks to frontends
through addressed ports.

`Orchestrator` owns runtime routing, `GatewayEventSink` projects typed lifecycle
payloads into frontend packages, and `EventBus` prioritizes inbound packages only.
Outbound packages go directly to each frontend's addressed port.
"""

from __future__ import annotations

from aiix.orchestration.event_bus import EventBus
from aiix.orchestration.event_contract import Payload, Source
from aiix.orchestration.ports import (
    InterfaceEndpoint,
    OrchestratorEndpoint,
    PortPackage,
)
from aiix.orchestration.event_sink import GatewayEventSink
from aiix.orchestration.orchestrator import (
    Orchestrator,
    RuntimeToolGateway,
)
from aiix.orchestration.session_service import SessionService

__all__ = [
    "EventBus",
    "PortPackage",
    "InterfaceEndpoint",
    "OrchestratorEndpoint",
    "Payload",
    "Source",
    "GatewayEventSink",
    "Orchestrator",
    "RuntimeToolGateway",
    "SessionService",
]
