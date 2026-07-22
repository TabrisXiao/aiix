"""aiix TUI — a terminal frontend that talks to the aiix backend over stdio.

This package is a *pure protocol client*. It launches the backend as a subprocess
and communicates only through the framed stdio protocol. It must not import backend
runtime, application, storage, or config modules — the only shared surface is the
wire format (framing + envelope helpers). See docs/tui.md.
"""

__all__ = ["__version__"]

__version__ = "0.1.0"
