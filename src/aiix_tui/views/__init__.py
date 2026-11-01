"""Interchangeable output views for the TUI, selected by the session's engine.

``BaseView`` is the standard presentation. An engine that wants its own look
registers a ``BaseView`` subclass in ``ENGINE_VIEWS``; every other engine, and a
session whose engine is not known yet, gets ``BaseView``.
"""

from __future__ import annotations

from aiix_tui.views.base import BaseView
from aiix_tui.views.contract import InterfaceView, ViewHost

# Engine name (as stored on the session's main agent) -> view class.
ENGINE_VIEWS: dict[str, type[InterfaceView]] = {}


def view_class_for_engine(engine: str | None) -> type[InterfaceView]:
    """Return the view registered for one engine, or ``BaseView``."""

    return ENGINE_VIEWS.get(engine or "", BaseView)


__all__ = [
    "BaseView",
    "ENGINE_VIEWS",
    "InterfaceView",
    "ViewHost",
    "view_class_for_engine",
]
