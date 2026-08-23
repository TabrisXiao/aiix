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

    ``target_runtime_id`` is chosen by trusted runtime infrastructure, never copied
    from model-authored package data. It lets a job report to the subagent that
    started it, while an explicit durable handoff can redirect that same completion
    to the parent.
    """

    session_id: str
    signature: str
    origin: str
    content: str
    info_id: str
    # The reporter's durable signature (a job signature or subagent work key).
    # This is correlation content, not a runtime address.
    reporter_signature: str = ""
    success: bool = True
    target_runtime_id: str | None = None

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
        if self.target_runtime_id is not None and not self.target_runtime_id.strip():
            raise ValueError("Background result target_runtime_id must not be empty.")


BackgroundResultSink = Callable[[BackgroundResult], bool]
