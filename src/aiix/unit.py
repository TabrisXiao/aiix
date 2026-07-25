"""Shared lifecycle and health contract for the major aiix backend units."""

from __future__ import annotations

import threading
from dataclasses import dataclass
from enum import Enum


class UnitStatusCode(str, Enum):
    """The three health states exposed by every backend unit."""

    GOOD = "Good"
    NONE = "None"
    ERROR = "Error"


@dataclass(slots=True, frozen=True)
class UnitStatus:
    """One unit health result.

    ``message`` is intentionally empty for healthy and absent units and contains
    the failure detail only for ``Error``.
    """

    status: UnitStatusCode
    message: str = ""

    def to_dict(self) -> dict[str, str]:
        """Return a JSON-friendly status representation."""

        return {"status": self.status.value, "message": self.message}

    def __iter__(self):
        """Allow convenient ``status, message = unit.check_status()`` unpacking."""

        yield self.status.value
        yield self.message


class AiixUnit:
    """Provide a small, thread-safe lifecycle shared by backend units.

    Concrete units may override ``_on_start`` and ``_on_stop`` for resource
    management. Constructors call ``start`` once their own dependencies have
    been assigned, so a successfully constructed unit begins in ``Good``.
    """

    def __init__(self) -> None:
        self._unit_lock = threading.RLock()
        self._unit_status = UnitStatus(UnitStatusCode.NONE)

    def check_status(self) -> UnitStatus:
        """Return the unit's current health without mutating it."""

        self._ensure_unit_state()
        with self._unit_lock:
            return self._unit_status

    def start(self) -> UnitStatus:
        """Initialize the unit and mark it healthy."""

        self._ensure_unit_state()
        with self._unit_lock:
            if self._unit_status.status is UnitStatusCode.GOOD:
                return self._unit_status
            try:
                self._on_start()
            except Exception as exc:
                self._unit_status = UnitStatus(UnitStatusCode.ERROR, str(exc))
                raise
            self._unit_status = UnitStatus(UnitStatusCode.GOOD)
            return self._unit_status

    def stop(self) -> UnitStatus:
        """Release the unit and mark it absent."""

        self._ensure_unit_state()
        with self._unit_lock:
            if self._unit_status.status is UnitStatusCode.NONE:
                return self._unit_status
            try:
                self._on_stop()
            except Exception as exc:
                self._unit_status = UnitStatus(UnitStatusCode.ERROR, str(exc))
                raise
            self._unit_status = UnitStatus(UnitStatusCode.NONE)
            return self._unit_status

    def reset(self) -> UnitStatus:
        """Restart the unit using its existing configuration."""

        self.stop()
        return self.start()

    def _mark_error(self, error: Exception | str) -> UnitStatus:
        """Record an operational error for subclasses handling failures."""

        self._ensure_unit_state()
        with self._unit_lock:
            self._unit_status = UnitStatus(UnitStatusCode.ERROR, str(error))
            return self._unit_status

    def _on_start(self) -> None:
        """Subclass hook invoked by ``start``."""

    def _on_stop(self) -> None:
        """Subclass hook invoked by ``stop``."""

    def _ensure_unit_state(self) -> None:
        """Initialize lifecycle fields for legacy subclasses that skipped super().

        A few injected test/provider adapters subclass a unit and historically did
        not call the parent constructor. Treat an already-constructed legacy
        adapter as healthy while still giving it the full lifecycle thereafter.
        """

        if not hasattr(self, "_unit_lock"):
            self._unit_lock = threading.RLock()
        if not hasattr(self, "_unit_status"):
            self._unit_status = UnitStatus(UnitStatusCode.GOOD)


# Readable compatibility spelling for callers that prefer the project acronym.
AIIXUnit = AiixUnit
