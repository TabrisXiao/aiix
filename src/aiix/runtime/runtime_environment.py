"""Runtime environment helpers for session context injection."""

from __future__ import annotations

import os
import platform
import sys
from pathlib import Path


def collect_runtime_environment_info() -> dict[str, object]:
    """Collect non-sensitive runtime facts for model context and inspection.

    This intentionally avoids environment variables, usernames, network details,
    and secrets. The goal is to give the agent enough local context to avoid
    obvious platform mistakes without exposing private machine state.
    """

    return {
        "os": platform.system() or "unknown",
        "os_release": platform.release() or "unknown",
        "os_version": platform.version() or "unknown",
        "platform": platform.platform() or "unknown",
        "machine": platform.machine() or "unknown",
        "shell": detect_shell_hint(),
        "shell_stdin": "disabled (non-interactive)",
        "python_version": platform.python_version(),
        "python_executable": sys.executable,
        "current_working_directory": str(Path.cwd()),
    }


def detect_shell_hint() -> str:
    """Return a best-effort shell hint without probing process internals.

    The backend process may be launched by a UI rather than a human shell, so
    this is only a hint. It is still useful context for Windows-vs-Unix command
    selection and for local debugging.
    """

    explicit_shell = os.getenv("SHELL")
    if explicit_shell:
        return explicit_shell

    comspec = os.getenv("COMSPEC") or os.getenv("ComSpec")
    if comspec:
        return comspec

    if os.getenv("PSModulePath"):
        return "powershell"

    return "unknown"


def format_runtime_environment_heads_up(info: dict[str, object] | None = None) -> str:
    """Format runtime facts as a compact system message for new sessions."""

    environment = info or collect_runtime_environment_info()
    ordered_keys = [
        "os",
        "os_release",
        "platform",
        "machine",
        "shell",
        "shell_stdin",
        "python_version",
        "python_executable",
        "current_working_directory",
    ]
    lines = [
        "User's runtime environment:",
    ]
    for key in ordered_keys:
        value = environment.get(key)
        if value is not None:
            lines.append(f"- {key}: {value}")
    return "\n".join(lines)
