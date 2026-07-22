"""Customizable configuration for the interface-protocol layer.

Both frontends (the plain-text CLI and the rendered TUI) launch and configure the
backend the same way, so the settings that used to live in the CLI/TUI live here
instead. Settings resolve with a clear precedence (later wins):

1. built-in defaults
2. `~/.aiix_cli/config.json` (shared customization folder; see docs/tui.md §6)
3. environment (e.g. `OPENAI_API_KEY`)
4. explicit overrides passed by the frontend (CLI flags, TUI options)

Unknown keys in the config file are ignored so the file stays forward-compatible.
"""

from __future__ import annotations

import json
import os
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

DEFAULT_CONFIG_DIR = Path.home() / ".aiix_cli"
DEFAULT_CONFIG_PATH = DEFAULT_CONFIG_DIR / "config.json"


def _detect_repo_root() -> Path:
    """Return the repository root that contains the backend `src` tree.

    `src/aiix_interface/config.py` -> parents[2] is the repo root. This lets the
    layer launch the backend from a source checkout without an install step.
    """

    return Path(__file__).resolve().parents[2]


@dataclass
class InterfaceConfig:
    """Hold the resolved settings the interface layer uses to run a session."""

    # How to launch the backend subprocess.
    backend_command: list[str]
    backend_cwd: Path
    backend_env: dict[str, str] = field(default_factory=dict)

    # Session defaults forwarded to the backend as `session_config`.
    session_title: str = "CLI Session"
    session_config: dict[str, Any] = field(default_factory=dict)
    api_key: str | None = None

    # Timeouts (seconds).
    request_timeout: float = 60.0
    drain_timeout: float = 60.0

    @classmethod
    def default(cls) -> "InterfaceConfig":
        """Return the built-in defaults for a local source checkout."""

        repo_root = _detect_repo_root()
        return cls(
            backend_command=[sys.executable, "-m", "aiix.main", "--mode", "stdio"],
            backend_cwd=repo_root,
            backend_env={"PYTHONPATH": str(repo_root / "src")},
        )

    @classmethod
    def load(
        cls,
        *,
        config_path: Path | None = None,
        api_key: str | None = None,
        session_overrides: dict[str, Any] | None = None,
    ) -> "InterfaceConfig":
        """Resolve configuration from defaults, the config file, env, and overrides."""

        config = cls.default()
        config._apply_file(_read_json(config_path or DEFAULT_CONFIG_PATH))

        env_key = os.getenv("OPENAI_API_KEY")
        if env_key and not config.api_key:
            config.api_key = env_key

        if api_key:
            config.api_key = api_key
        if session_overrides:
            config.session_config.update(
                {key: value for key, value in session_overrides.items() if value is not None}
            )
        return config

    def build_session_config(self) -> dict[str, Any] | None:
        """Return the session_config to send on session creation, if any.

        The raw API key is seeded here so the backend moves it into its in-memory
        secret store; it is never persisted by the backend.
        """

        merged = dict(self.session_config)
        if self.api_key:
            merged["api_key"] = self.api_key
        return merged or None

    def build_backend_env(self) -> dict[str, str]:
        """Return the environment for the backend subprocess."""

        env = dict(os.environ)
        env.update(self.backend_env)
        return env

    def _apply_file(self, file_data: dict[str, Any]) -> None:
        """Merge a parsed config-file mapping over the current values."""

        backend = file_data.get("backend")
        if isinstance(backend, dict):
            python = backend.get("python")
            args = backend.get("args")
            if isinstance(python, str) and python.strip():
                self.backend_command = [python, *self.backend_command[1:]]
            if isinstance(args, list) and all(isinstance(item, str) for item in args):
                self.backend_command = [self.backend_command[0], *args]

        session = file_data.get("session")
        if isinstance(session, dict):
            self.session_config.update(
                {key: value for key, value in session.items() if value is not None}
            )

        title = file_data.get("session_title")
        if isinstance(title, str) and title.strip():
            self.session_title = title


def _read_json(path: Path) -> dict[str, Any]:
    """Read one JSON config file, returning an empty mapping when absent or bad."""

    try:
        raw = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return {}
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    return parsed if isinstance(parsed, dict) else {}
