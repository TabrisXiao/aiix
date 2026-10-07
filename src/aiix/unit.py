"""Shared lifecycle contract for the major aiix backend units."""

from __future__ import annotations

import threading


class AiixUnit:
    """Provide a small, thread-safe start/stop lifecycle shared by backend units.

    Concrete units may override ``_on_start`` and ``_on_stop`` for resource
    management. Constructors call ``start`` once their own dependencies have
    been assigned, so a successfully constructed unit begins started.

    A unit has no health status of its own: runtime health is the runtime status
    (`idle`/`active`/`error`/`lost`), and the orchestrator status summary is built
    from runtimes and module errors.
    """

    def __init__(self) -> None:
        self._unit_lock = threading.RLock()
        self._started = False

    @property
    def started(self) -> bool:
        """Return whether ``start`` completed and ``stop`` has not run since."""

        with self._unit_lock:
            return self._started

    def start(self) -> None:
        """Initialize the unit; a no-op when it is already started."""

        with self._unit_lock:
            if self._started:
                return
            self._on_start()
            self._started = True

    def stop(self) -> None:
        """Release the unit; a no-op when it is not started."""

        with self._unit_lock:
            if not self._started:
                return
            self._on_stop()
            self._started = False

    def reset(self) -> None:
        """Restart the unit using its existing configuration."""

        self.stop()
        self.start()

    def _on_start(self) -> None:
        """Subclass hook invoked by ``start``."""

    def _on_stop(self) -> None:
        """Subclass hook invoked by ``stop``."""
