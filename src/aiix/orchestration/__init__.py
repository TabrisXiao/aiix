"""The aiix orchestration layer.

The orchestration layer is the always-on communication center between a frontend
and the agent runtime. It hosts the session, run, memory, and secret services,
owns run concurrency and interruption, executes tools, and talks to the frontend
through one bidirectional gateway conduit, `EventBus`.

This package replaces the former `aiix.application` core: `Orchestrator` supersedes
`ApplicationCore`, `GatewayEventSink` supersedes the transport-specific
`OutputChannel`/`CoreRuntimeEventSink`, and `EventBus` is the single seam every
message crosses in both directions.
"""

from __future__ import annotations

from aiix.orchestration.event_bus import EventBus, RenderNotice
from aiix.orchestration.event_contract import Event, EventType, Payload, Source
from aiix.orchestration.event_sink import GatewayEventSink
from aiix.orchestration.orchestrator import (
    BusToolGateway,
    Orchestrator,
    PendingToolExecs,
)
from aiix.orchestration.run_service import RunService
from aiix.orchestration.session_service import SessionService

__all__ = [
    "EventBus",
    "RenderNotice",
    "Event",
    "EventType",
    "Payload",
    "Source",
    "GatewayEventSink",
    "Orchestrator",
    "BusToolGateway",
    "PendingToolExecs",
    "RunService",
    "SessionService",
]
