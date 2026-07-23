"""Cooperative cancellation primitive for interruptible runtime work.

The agent runtime loop is long-running: it makes model calls and executes tools
across several iterations. To let the application core stop a run in flight (for
example when a user sends `request.run.stop` while a run is active), the runtime
checks a `CancellationToken` at safe points between steps rather than being
killed from the outside.

The token is intentionally tiny — a thread-safe flag. The producer (the
application core) calls `cancel()`; the consumer (the runtime) polls
`is_cancelled()` and unwinds cooperatively. This keeps interruption predictable:
storage stays consistent because the runtime always stops at a checkpoint, never
mid-write.
"""

from __future__ import annotations

import threading


class CancellationToken:
    """Carry a thread-safe cancellation flag between core and runtime.

    One token belongs to one run. The application core keeps a reference so it
    can signal cancellation from a different thread than the one executing the
    run, and the runtime polls the same token as it works.
    """

    def __init__(self) -> None:
        """Create a token in the not-cancelled state."""

        self._event = threading.Event()

    def cancel(self) -> None:
        """Request cancellation of the associated run."""

        self._event.set()

    def is_cancelled(self) -> bool:
        """Return whether cancellation has been requested."""

        return self._event.is_set()

    def wait(self, timeout: float | None = None) -> bool:
        """Block until cancellation is requested or the timeout elapses.

        Returns True if cancellation was requested. A tool executor watchdog uses
        this to kill a live subprocess the moment its run is interrupted, instead
        of polling `is_cancelled()` in a busy loop.
        """

        return self._event.wait(timeout=timeout)

    def raise_if_cancelled(self) -> None:
        """Raise `RunCancelled` when cancellation has been requested.

        Callers that prefer exception-based unwinding over polling can use this
        at a checkpoint to abort the current step immediately.
        """

        if self._event.is_set():
            raise RunCancelled()


class RunCancelled(Exception):
    """Raised internally to unwind a run that was cancelled cooperatively.

    The runtime catches this to finalize an interrupted run cleanly instead of
    treating the stop as a failure.
    """
