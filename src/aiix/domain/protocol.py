"""Shared identifier and timestamp helpers.

The message envelope itself now lives in `aiix.orchestration.event_contract` as the
typed `Event` contract — the orchestration layer, the runtime, and the frontend pass
`Event` objects, not dicts, so there is no wire envelope in process.

What remains here are the two primitives several layers share: stable prefixed ids
(request ids, exec ids, record ids) and a UTC timestamp for stored records. A future
wire bridge for a separate-process UI is what would re-introduce wire fields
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
