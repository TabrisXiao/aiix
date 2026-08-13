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
from collections.abc import Callable


class CancellationToken:
    """Carry a thread-safe cancellation flag between core and runtime.

    One token belongs to one run. The application core keeps a reference so it
    can signal cancellation from a different thread than the one executing the
    run, and the runtime polls the same token as it works.
    """

    def __init__(self) -> None:
        """Create a token in the not-cancelled state."""

        self._event = threading.Event()
        self._lock = threading.Lock()
        self._callbacks: set[Callable[[], None]] = set()

    def cancel(self) -> None:
        """Request cancellation of the associated run."""

        with self._lock:
            if self._event.is_set():
                return
            self._event.set()
            callbacks = tuple(self._callbacks)
            self._callbacks.clear()
        for callback in callbacks:
            try:
                callback()
            except Exception:  # noqa: BLE001
                pass

    def add_callback(self, callback: Callable[[], None]) -> Callable[[], None]:
        """Invoke `callback` synchronously on cancellation and return a remover."""

        with self._lock:
            if self._event.is_set():
                run_now = True
            else:
                self._callbacks.add(callback)
                run_now = False
        if run_now:
            callback()

        def remove() -> None:
            """Detach the callback when the dependent operation finishes first."""

            with self._lock:
                self._callbacks.discard(callback)

        return remove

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
