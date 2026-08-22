"""Shared identifier and timestamp helpers.

The in-process envelope lives in `aiix.orchestration.ports` as `PortPackage`.
Workflow payloads live in `aiix.orchestration.event_contract`; receiver-owned
`PortDataType` enums select their handlers.

What remains here are the two primitives several layers share: stable prefixed ids
(workflow signatures, exec ids, record ids) and a UTC timestamp for stored records. A future
wire bridge for a separate-process UI would introduce wire fields
(`schema_version`, `id`, `timestamp`, `direction`) at the boundary, built on top of
these helpers.
"""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import uuid4


def utc_now_iso() -> str:
    """Return the current UTC timestamp in ISO 8601 format."""

    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def new_message_id(prefix: str) -> str:
    """Create a simple prefixed unique identifier."""

    return f"{prefix}_{uuid4().hex[:12]}"
