"""The aiix orchestration layer.

The orchestration layer is the always-on communication center between a frontend
and the agent runtime. It hosts the session, run, memory, and secret services,
owns run concurrency and interruption, executes tools, and talks to the frontend
through one bidirectional gateway conduit, `InterfaceIO`.

This package replaces the former `aiix.application` core: `Orchestrator` supersedes
`ApplicationCore`, `GatewayEventSink` supersedes the transport-specific
`OutputChannel`/`CoreRuntimeEventSink`, and `InterfaceIO` is the single seam every
message crosses in both directions.
"""

from __future__ import annotations

from aiix.orchestration.event_sink import GatewayEventSink
from aiix.orchestration.io import InterfaceIO, IOMessage
from aiix.orchestration.orchestrator import (
    IOToolGateway,
    Orchestrator,
    PendingToolExecs,
)
from aiix.orchestration.run_service import RunService
from aiix.orchestration.session_service import SessionService

__all__ = [
    "InterfaceIO",
    "IOMessage",
    "GatewayEventSink",
    "Orchestrator",
    "IOToolGateway",
    "PendingToolExecs",
    "RunService",
    "SessionService",
]
