"""The vocabulary other runtimes use when updating an agent runtime.

The agent runtime owns this set. A reporting runtime chooses from it, which is how it
says whether an update is worth thinking about — not by setting a flag of its own.
Keeping the choice inside a closed vocabulary means new kinds are added here, with
their mark decided in the same place, rather than each producer inventing a policy.

What an update is *about* travels alongside it in the package data (a job signature,
a status, the content itself). This enum answers only one question: does it wake the
model?
"""

from __future__ import annotations

from enum import Enum


class AgentUpdateType(Enum):
    """How an agent runtime should treat one incoming update.

    `.value` is the stable wire string; `.warrants_inference` is what the kind means.
    """

    # Carries something the agent should reason about. Applied to context, then the
    # agent runs.
    UPDATE = ("update", True)

    # Reports where the work stands rather than what it produced — accepted, started,
    # still running, which runtime now owns it. Any request can report status this way.
    # For an agent runtime this never warrants inference: it records what the agent is
    # waiting on, but gives it nothing to reason about, and inferring on every status
    # change would spend a model call to say nothing.
    STATUS_UPDATE = ("status_update", False)

    def __new__(cls, wire: str, warrants_inference: bool) -> "AgentUpdateType":
        """Bind the wire string to its inference mark."""

        member = object.__new__(cls)
        member._value_ = wire
        member.warrants_inference = warrants_inference
        return member

    @classmethod
    def parse(cls, value: object) -> "AgentUpdateType | None":
        """Return the update type for a wire value, or None if it is not one."""

        if not isinstance(value, str):
            return None
        try:
            return cls(value)
        except ValueError:
            return None
