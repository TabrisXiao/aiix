"""The contract between ``AiixApp`` and an interchangeable output view.

A view is the widget that owns the output panel: it turns every visible backend
package and frontend notice into transcript entries, pending indicators, and
in-place status lines. The app keeps everything outside that panel (header,
composer, inline interactions, status bar, event inspector) and lends the view a
narrow ``ViewHost`` for the few effects that land there.
"""

from __future__ import annotations

from typing import Any, Protocol

from textual.containers import Vertical

from aiix.orchestration.ports import PortPackage
from aiix_interface import GatewayClient, RenderNotice


class ViewHost(Protocol):
    """What a view may ask of the app that hosts it."""

    @property
    def client(self) -> GatewayClient:
        """Return the shared gateway client (read-only use: work and session state)."""

    def set_run_state(self, text: str) -> None:
        """Show a transient run-state phrase in the status bar."""

    def refresh_status(self) -> None:
        """Rebuild the status bar, including the view's activity summary."""

    def end_run(self) -> None:
        """Close the visible run: reset the view and return the status to ready."""

    def apply_session_update(self, data: dict[str, Any]) -> None:
        """Apply backend session metadata (title, area, usage) to app chrome."""

    def apply_context_usage(self, tokens: int, window: int | None) -> None:
        """Show the main agent's latest provider-reported context size."""

    def request_tool_confirmation(
        self,
        data: dict[str, Any],
        *,
        label: str,
        description: str,
    ) -> None:
        """Ask the user to approve one tool call through the inline picker."""


class InterfaceView(Vertical):
    """Base class for every output view; subclasses supply the presentation.

    The app only calls the methods below. Rendering runs on Textual's main
    thread; ``conversation_history`` alone may be called from worker threads.
    """

    DEFAULT_CSS = """
    InterfaceView {
        width: 1fr;
        height: 1fr;
    }
    """

    def __init__(self, host: ViewHost, **kwargs: Any) -> None:
        """Remember the hosting app; widgets are composed by the subclass."""

        super().__init__(**kwargs)
        self.host = host

    def render_item(self, item: PortPackage | RenderNotice) -> None:
        """Render one filtered backend package or frontend-local notice."""

        raise NotImplementedError

    def render_user(self, text: str) -> None:
        """Render one message the user submitted."""

        raise NotImplementedError

    def render_system(self, text: str) -> None:
        """Render one frontend system line."""

        raise NotImplementedError

    def render_error(self, text: str) -> None:
        """Render one frontend error line."""

        raise NotImplementedError

    def begin_run(self) -> None:
        """Reset per-run presentation state for a newly submitted run."""

        raise NotImplementedError

    def end_run(self) -> None:
        """Clear per-run presentation state and pending indicators."""

        raise NotImplementedError

    def reset(self) -> None:
        """Forget all session presentation state before a session is replayed."""

        raise NotImplementedError

    def clear(self) -> None:
        """Clear the visible output in response to ``/clear``."""

        raise NotImplementedError

    def reflow(self) -> None:
        """Re-render the output for a new terminal width."""

        raise NotImplementedError

    def activity_status_text(self) -> str:
        """Return a short summary of live detached work for the status bar."""

        return ""

    def conversation_history(self) -> str:
        """Return a thread-safe plain-text snapshot of the visible conversation."""

        raise NotImplementedError
