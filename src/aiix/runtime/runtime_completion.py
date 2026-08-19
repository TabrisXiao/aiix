"""Final results reported by background runtimes to the session that started them."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable


@dataclass(slots=True, frozen=True)
class BackgroundResult:
    """Describe the final response of one piece of background work.

    This is not a new message arriving at a session — it is the resolution of a
    request the session agent is already waiting on. ``signature`` is the originating
    tool-call signature, which is what lets the open request be closed rather than a
    fresh, uncorrelated message being appended.

    The submitting service is bound to an orchestrator-owned session, so source and
    target runtime IDs are deliberately absent: the orchestrator derives routing, and
    a model-authored runtime cannot address or spoof a target. ``origin`` preserves
    provenance for the context projection.
    """

    session_id: str
    signature: str
    origin: str
    content: str
    info_id: str
    # The runtime reporting — which job or subagent this is about. Content the
    # requester can use, not an address: routing stays with the orchestrator.
    runtime_id: str = ""
    success: bool = True

    def __post_init__(self) -> None:
        if not self.session_id.strip():
            raise ValueError("Background result session_id must not be empty.")
        if not self.signature.strip():
            raise ValueError("Background result signature must not be empty.")
        if not self.origin.strip():
            raise ValueError("Background result origin must not be empty.")
        if not self.content.strip():
            raise ValueError("Background result content must not be empty.")
        if not self.info_id.strip():
            raise ValueError("Background result info_id must not be empty.")


BackgroundResultSink = Callable[[BackgroundResult], None]
