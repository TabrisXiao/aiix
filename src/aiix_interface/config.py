"""Customizable configuration for the interface-protocol layer.

Both frontends (the plain-text CLI and the rendered TUI) launch and configure the
backend the same way, so the settings that used to live in the CLI/TUI live here
instead. Settings resolve with a clear precedence (later wins):

1. built-in defaults
2. `<workspace>/config.json` (the `.aiix` workspace folder; see §5 of
   docs/interface-protocol.md)
3. environment (e.g. `OPENAI_API_KEY`)
4. explicit overrides passed by the frontend (CLI flags, TUI options)

The **workspace** is a per-user `.aiix` folder that holds `config.json`, a
`sessions/` folder (backend session data, for restore), and a `temp/` folder. It
lives at `~/.aiix` by default, or at `$AIIX_HOME` when set (tests point that at a
temporary directory). The interface layer creates it and tells the backend to use
it (see `InterfaceProtocol`).

Unknown keys in the config file are ignored so the file stays forward-compatible.
"""

from __future__ import annotations

import json
import os
import sys
from dataclasses import dataclass, field
from importlib import resources
from pathlib import Path
from typing import Any

WORKSPACE_ENV = "AIIX_HOME"
DEFAULT_WORKSPACE_DIR = ".aiix"
CONFIG_FILENAME = "config.json"
SESSIONS_DIRNAME = "sessions"
TEMP_DIRNAME = "temp"

# The initial config.json shipped with the package. A fresh workspace copies this
# file verbatim, and it is also the source of first-run defaults before the copy
# is written. The inline fallback keeps the layer working if the bundled resource
# cannot be read (e.g. an unusual install layout).
BUNDLED_CONFIG_RESOURCE = "default_config.json"
_FALLBACK_CONFIG_TEXT = """{
  "cli": {
    "develop_mode": false
  },
  "secrets": {
    "service": "aiix",
    "name": "openai_api_key",
    "use_credential_store": true
  }
}
"""


def bundled_config_text() -> str:
    """Return the text of the bundled initial config.json."""

    try:
        return (
            resources.files("aiix_interface")
            .joinpath(BUNDLED_CONFIG_RESOURCE)
            .read_text(encoding="utf-8")
        )
    except (FileNotFoundError, OSError, ModuleNotFoundError):
        return _FALLBACK_CONFIG_TEXT


def _bundled_config_dict() -> dict[str, Any]:
    """Return the bundled initial config parsed as a mapping."""

    try:
        parsed = json.loads(bundled_config_text())
    except json.JSONDecodeError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def default_workspace() -> Path:
    """Return the workspace folder: `$AIIX_HOME`, else `~/.aiix`."""

    override = os.getenv(WORKSPACE_ENV)
    if override and override.strip():
        return Path(override).expanduser()
    return Path.home() / DEFAULT_WORKSPACE_DIR


def _detect_repo_root() -> Path:
    """Return the repository root that contains the backend `src` tree.

    `src/aiix_interface/config.py` -> parents[2] is the repo root. This lets the
    layer launch the backend from a source checkout without an install step.
    """

    return Path(__file__).resolve().parents[2]


@dataclass
class InterfaceConfig:
    """Hold the resolved settings the interface layer uses to run a session."""

    # The per-user `.aiix` workspace (config.json, sessions/, temp/).
    workspace: Path

    # How to launch the backend subprocess.
    backend_command: list[str]
    backend_cwd: Path
    backend_env: dict[str, str] = field(default_factory=dict)

    # Interface-layer behavior (the `cli` section of config.json).
    develop_mode: bool = False

    # Session settings forwarded to the backend as `session_config`. These are set
    # programmatically (e.g. `session_overrides`), not from config.json — the
    # config file holds no session information.
    session_title: str = "CLI Session"
    session_config: dict[str, Any] = field(default_factory=dict)
    api_key: str | None = None

    # Persistent secret storage (OS credential vault).
    secret_name: str = "openai_api_key"
    credential_service: str = "aiix"
    use_credential_store: bool = True

    # Timeouts (seconds).
    request_timeout: float = 60.0
    drain_timeout: float = 60.0

    @classmethod
    def default(cls, workspace: Path | None = None) -> "InterfaceConfig":
        """Return the built-in defaults for a local source checkout."""

        repo_root = _detect_repo_root()
        return cls(
            workspace=workspace or default_workspace(),
            backend_command=[sys.executable, "-m", "aiix.main", "--mode", "stdio"],
            backend_cwd=repo_root,
            backend_env={"PYTHONPATH": str(repo_root / "src")},
        )

    @classmethod
    def load(
        cls,
        *,
        workspace: Path | None = None,
        config_path: Path | None = None,
        api_key: str | None = None,
        session_overrides: dict[str, Any] | None = None,
    ) -> "InterfaceConfig":
        """Resolve configuration from defaults, the config file, env, and overrides.

        The config file is read from `<workspace>/config.json` unless an explicit
        `config_path` is given.
        """

        config = cls.default(workspace=workspace)
        if config_path is not None:
            file_data = _read_json(config_path)
        elif config.config_path.exists():
            file_data = _read_json(config.config_path)
        else:
            # First run: the workspace copy is written on start()/reinit; use the
            # bundled initial config for defaults in the meantime.
            file_data = _bundled_config_dict()
        config._apply_file(file_data)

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

    @property
    def config_path(self) -> Path:
        """Return the path to `config.json` inside the workspace."""

        return self.workspace / CONFIG_FILENAME

    @property
    def sessions_dir(self) -> Path:
        """Return the workspace folder holding backend session data (for restore)."""

        return self.workspace / SESSIONS_DIRNAME

    @property
    def temp_dir(self) -> Path:
        """Return the workspace folder for temporary files."""

        return self.workspace / TEMP_DIRNAME

    def ensure_workspace(self, force: bool = False) -> dict[str, Any]:
        """Create the `.aiix` workspace structure, returning what was (re)created.

        Lays out `<workspace>/{config.json, sessions/, temp/}`. `config.json` is a
        verbatim copy of the bundled initial config, written only when absent (so a
        user's edits are never overwritten) — unless `force` is set, which the
        `/reinit` command uses to reset the config to the initial one.
        """

        created: dict[str, Any] = {"workspace": str(self.workspace)}
        created["workspace_created"] = not self.workspace.exists()

        for path in (self.workspace, self.sessions_dir, self.temp_dir):
            path.mkdir(parents=True, exist_ok=True)

        write_config = force or not self.config_path.exists()
        if write_config:
            self.config_path.write_text(bundled_config_text(), encoding="utf-8")
        created["config_written"] = write_config
        created["config_path"] = str(self.config_path)
        created["sessions_dir"] = str(self.sessions_dir)
        created["temp_dir"] = str(self.temp_dir)
        return created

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
        """Return the environment for the backend subprocess.

        The workspace is passed to the backend so it stores session data under
        `<workspace>/sessions` (restorable) and has a temp/workspace folder to use.
        """

        env = dict(os.environ)
        env.update(self.backend_env)
        env["AIIX_WORKSPACE"] = str(self.workspace)
        env["AIIX_DATA_ROOT"] = str(self.sessions_dir)
        env["AIIX_TEMP_DIR"] = str(self.temp_dir)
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

        cli = file_data.get("cli")
        if isinstance(cli, dict):
            develop_mode = cli.get("develop_mode")
            if isinstance(develop_mode, bool):
                self.develop_mode = develop_mode

        secrets = file_data.get("secrets")
        if isinstance(secrets, dict):
            service = secrets.get("service")
            name = secrets.get("name")
            use_store = secrets.get("use_credential_store")
            if isinstance(service, str) and service.strip():
                self.credential_service = service.strip()
            if isinstance(name, str) and name.strip():
                self.secret_name = name.strip()
            if isinstance(use_store, bool):
                self.use_credential_store = use_store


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
