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
temporary directory). The frontend prepares it before `GatewayClient` initializes
the orchestration workspace.

Unknown keys in the config file are ignored so the file stays forward-compatible.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
from dataclasses import dataclass, field
from importlib import resources
from pathlib import Path
from typing import Any

WORKSPACE_ENV = "AIIX_HOME"
DEFAULT_WORKSPACE_DIR = ".aiix"
CONFIG_FILENAME = "config.json"
SESSIONS_DIRNAME = "sessions"
TEMP_DIRNAME = "temp"

# The frontend-owned defaults shipped with the package: the `cli` and `secrets`
# sections. When preparing the workspace, the frontend combines these with the
# backend's default `core` (from `default_core_config`) into the full config.json it
# writes before the backend starts (see `InterfaceConfig.ensure_workspace`). This
# file is also the source of first-run defaults before a workspace config.json
# exists. The inline fallback keeps the layer working if the resource cannot be read.
BUNDLED_CONFIG_PACKAGE = "aiix_interface"
BUNDLED_CONFIG_RESOURCE = "default_config.json"
_FALLBACK_CONFIG_TEXT = """{
  "cli": {
    "develop_mode": false,
    "setup": {
      "suppress_tool_output": true,
      "tool_call_policy": "auto"
    }
  },
  "secrets": {
    "openai_api_key": {
      "type": "PAT",
      "use_credential_store": true
    },
    "claude_api_key": {
      "type": "PAT",
      "use_credential_store": true
    }
  }
}
"""

# Fixed namespace under which the OS credential vault stores aiix secrets. It is a
# constant, not a config knob: every credential is scoped to one product ("aiix"),
# so the per-secret identity is its `name`, not a per-install service string.
CREDENTIAL_SERVICE = "aiix"
CREDENTIAL_ENVIRONMENT_VARIABLES = {
    "openai_api_key": "OPENAI_API_KEY",
    "claude_api_key": "ANTHROPIC_API_KEY",
}


def bundled_config_text() -> str:
    """Return the text of the bundled frontend defaults (`cli` + `secrets`)."""

    try:
        return (
            resources.files(BUNDLED_CONFIG_PACKAGE)
            .joinpath(BUNDLED_CONFIG_RESOURCE)
            .read_text(encoding="utf-8")
        )
    except (FileNotFoundError, OSError, ModuleNotFoundError):
        return _FALLBACK_CONFIG_TEXT


def _bundled_config_dict() -> dict[str, Any]:
    """Return the bundled frontend defaults parsed as a mapping."""

    try:
        parsed = json.loads(bundled_config_text())
    except json.JSONDecodeError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _backend_core_default() -> dict[str, Any]:
    """Return the backend's default `core` section from its bundled config.

    The backend owns `core` and exposes it through `default_core_config()`; the
    frontend uses it to prepare the full `config.json` before backend startup (see
    `_factory_config_text`).
    """

    try:
        from aiix.orchestration.workspace import default_core_config

        return dict(default_core_config())
    except Exception:  # noqa: BLE001 - a missing backend default just means no core
        return {}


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
    suppress_tool_output: bool = True
    tool_call_policy: str = "auto"

    # Session settings forwarded to the backend as `session_config`. These are set
    # programmatically (e.g. `session_overrides`). The default selected model is
    # loaded separately from `config.json`'s `core.agent.model`.
    session_title: str = "CLI Session"
    session_config: dict[str, Any] = field(default_factory=dict)
    api_key: str | None = None

    # Persistent secret storage (OS credential vault). `credential_name` is
    # resolved from the selected entry in `core.models` and matched against a key
    # in the `secrets` mapping. The vault namespace is fixed, not a config field.
    credential_name: str = "openai_api_key"
    use_credential_store: bool = True
    secrets: dict[str, dict[str, Any]] = field(default_factory=dict)
    models: dict[str, dict[str, str]] = field(default_factory=dict)
    current_model: str = "gpt-4.1-mini"

    # Timeouts (seconds).
    request_timeout: float = 60.0
    drain_timeout: float = 60.0

    @classmethod
    def default(cls, workspace: Path | None = None) -> "InterfaceConfig":
        """Return the built-in defaults for a local source checkout."""

        repo_root = _detect_repo_root()
        config = cls(
            workspace=workspace or default_workspace(),
            backend_command=[sys.executable, "-m", "aiix.main", "--mode", "stdio"],
            backend_cwd=repo_root,
            backend_env={"PYTHONPATH": str(repo_root / "src")},
        )
        config._apply_file({"core": _backend_core_default()})
        return config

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

        env_key = config.load_environment_api_key()
        if env_key and not config.api_key:
            config.api_key = env_key

        if api_key:
            config.api_key = api_key
        if session_overrides:
            config.session_config.update(
                {key: value for key, value in session_overrides.items() if value is not None}
            )
            selected_model = config.session_config.get("model")
            if isinstance(selected_model, str) and selected_model.strip():
                config.current_model = selected_model.strip()
                backend = config.models.get(config.current_model)
                if backend is not None:
                    config.credential_name = backend["credential_name"]
        return config

    @property
    def credential_service(self) -> str:
        """Return the fixed OS-vault namespace all aiix secrets are scoped under."""

        return CREDENTIAL_SERVICE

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
        """Ensure the workspace exists and holds a `config.json` for the backend.

        The frontend prepares the workspace **before** the backend starts: it creates
        the `~/.aiix` folder when absent and writes a full `config.json` — the
        backend's default `core` section (from its provided `default_core_config`)
        plus the frontend's own `cli`/`secrets` sections. The backend then only reads
        that file on `request.workspace.init`, and creates its own runtime subfolders
        (`temp/`, `sessions/`, `profiles/`, `memories/`) there.

        `config.json` is written when it does not yet exist, or when `force` is set
        (which `/reinit` uses to reset an edited file back to the factory default). An
        existing file is otherwise left untouched, so user edits survive.
        """

        created: dict[str, Any] = {"workspace": str(self.workspace)}
        created["workspace_created"] = not self.workspace.exists()
        self.workspace.mkdir(parents=True, exist_ok=True)

        write_config = force or not self.config_path.exists()
        if write_config:
            self.config_path.write_text(self._factory_config_text(), encoding="utf-8")
        created["config_written"] = write_config
        created["config_path"] = str(self.config_path)
        created["sessions_dir"] = str(self.sessions_dir)
        created["temp_dir"] = str(self.temp_dir)
        return created

    def _factory_config_text(self) -> str:
        """Return the full `config.json`: backend `core` + the frontend's sections.

        The backend's default `core` comes from `default_core_config()` — the tool
        the backend provides for exactly this — so the frontend can prepare a complete
        config ahead of backend startup without the backend ever writing the file.
        """

        combined: dict[str, Any] = {}
        core = _backend_core_default()
        if core:
            combined["core"] = core
        combined.update(_bundled_config_dict())
        return json.dumps(combined, indent=2, ensure_ascii=True) + "\n"

    def build_session_config(self) -> dict[str, Any] | None:
        """Return the session_config to send on session creation, if any.

        The raw API key is seeded here so the backend moves it into its in-memory
        secret store; it is never persisted by the backend.
        """

        merged = dict(self.session_config)
        if self.api_key:
            merged["api_key"] = self.api_key
        return merged or None

    def persist_selected_model(self, model: str) -> None:
        """Atomically save the default model used by future frontend sessions.

        Model selection is session-effective immediately, but it is also a user
        preference: saving it under ``core.agent.model`` makes the next CLI/TUI
        launch start with the same model. The integrated config is read and
        rewritten as a whole so unrelated backend, frontend, secret, and unknown
        extension keys remain intact.
        """

        normalized = model.strip()
        if not normalized:
            raise ValueError("The selected model must be a non-empty string.")

        self.workspace.mkdir(parents=True, exist_ok=True)
        if self.config_path.exists():
            try:
                parsed = json.loads(self.config_path.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise ValueError(
                    f"Cannot update invalid configuration at '{self.config_path}'."
                ) from exc
        else:
            parsed = json.loads(self._factory_config_text())
        if not isinstance(parsed, dict):
            raise ValueError(
                f"Cannot update configuration at '{self.config_path}': "
                "the root value is not an object."
            )

        core = parsed.setdefault("core", {})
        if not isinstance(core, dict):
            raise ValueError("Cannot save the model because 'core' is not an object.")
        agent = core.setdefault("agent", {})
        if not isinstance(agent, dict):
            raise ValueError("Cannot save the model because 'core.agent' is not an object.")
        agent["model"] = normalized

        temporary_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=self.config_path.parent,
                prefix=f".{self.config_path.name}.",
                suffix=".tmp",
                delete=False,
            ) as temporary:
                json.dump(parsed, temporary, indent=2, ensure_ascii=True)
                temporary.write("\n")
                temporary.flush()
                os.fsync(temporary.fileno())
                temporary_path = Path(temporary.name)
            os.replace(temporary_path, self.config_path)
        finally:
            if temporary_path is not None and temporary_path.exists():
                try:
                    temporary_path.unlink()
                except OSError:
                    pass

    def load_environment_api_key(self, credential_name: str | None = None) -> str | None:
        """Return the provider key exported for one logical credential."""

        name = credential_name or self.credential_name
        environment_name = CREDENTIAL_ENVIRONMENT_VARIABLES.get(name)
        if not environment_name:
            return None
        value = os.getenv(environment_name)
        return value.strip() if isinstance(value, str) and value.strip() else None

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
            setup = cli.get("setup")
            if isinstance(setup, dict):
                suppress_tool_output = setup.get("suppress_tool_output")
                if isinstance(suppress_tool_output, bool):
                    self.suppress_tool_output = suppress_tool_output
                tool_call_policy = setup.get("tool_call_policy")
                if isinstance(tool_call_policy, str) and tool_call_policy.strip():
                    self.tool_call_policy = tool_call_policy.strip().lower()

        # The selected agent model resolves its adapter and credential through the
        # core.models catalog. A legacy core.agent.credential_name remains a
        # fallback for older workspace files.
        core = file_data.get("core")
        agent = core.get("agent") if isinstance(core, dict) else None
        if isinstance(agent, dict):
            model = agent.get("model")
            if isinstance(model, str) and model.strip():
                self.current_model = model.strip()
            credential_name = agent.get("credential_name")
            if isinstance(credential_name, str) and credential_name.strip():
                self.credential_name = credential_name.strip()

        models = core.get("models") if isinstance(core, dict) else None
        if isinstance(models, dict):
            parsed_models: dict[str, dict[str, str]] = {}
            for raw_name, raw_backend in models.items():
                if not isinstance(raw_name, str) or not raw_name.strip():
                    continue
                if not isinstance(raw_backend, dict):
                    continue
                adapter = raw_backend.get("adapter_type")
                credential = raw_backend.get("credential_name")
                if not isinstance(adapter, str) or not adapter.strip():
                    continue
                if not isinstance(credential, str) or not credential.strip():
                    continue
                parsed_models[raw_name.strip()] = {
                    "adapter_type": adapter.strip().lower(),
                    "credential_name": credential.strip(),
                }
            merged_models = dict(self.models)
            merged_models.update(parsed_models)
            self.models = merged_models

        selected_backend = self.models.get(self.current_model)
        if selected_backend is not None:
            self.credential_name = selected_backend["credential_name"]

        parsed_secrets = self._parse_secret_entries(file_data.get("secrets"))
        if parsed_secrets:
            merged_secrets = dict(self.secrets)
            merged_secrets.update(parsed_secrets)
            self.secrets = merged_secrets

        secret_entry = self._select_secret_entry(parsed_secrets)
        if secret_entry is not None:
            name, settings = secret_entry
            if selected_backend is None:
                self.credential_name = name
            use_store = settings.get("use_credential_store")
            if isinstance(use_store, bool):
                self.use_credential_store = use_store

        session_model = self.session_config.get("model")
        if isinstance(session_model, str) and session_model.strip():
            self.current_model = session_model.strip()

    def _select_secret_entry(
        self,
        secrets: object,
    ) -> tuple[str, dict[str, Any]] | None:
        """Return the active secret entry, matched by key to `credential_name`.

        The canonical format is a mapping whose keys are credential names. The
        previous list format remains readable so existing workspace files continue
        to work. When no entry matches, the first valid entry is used so a
        single-secret config still resolves.
        """

        entries = list(self._parse_secret_entries(secrets).items())
        for name, settings in entries:
            if name == self.credential_name:
                return name, settings
        return entries[0] if entries else None

    @staticmethod
    def _parse_secret_entries(secrets: object) -> dict[str, dict[str, Any]]:
        """Normalize canonical mappings and legacy lists by credential name."""

        entries: dict[str, dict[str, Any]] = {}
        if isinstance(secrets, dict):
            for name, settings in secrets.items():
                if isinstance(name, str) and name.strip() and isinstance(settings, dict):
                    entries[name.strip()] = dict(settings)
        elif isinstance(secrets, list):
            for settings in secrets:
                if not isinstance(settings, dict):
                    continue
                name = settings.get("name")
                if isinstance(name, str) and name.strip():
                    entries[name.strip()] = {
                        key: value for key, value in settings.items() if key != "name"
                    }
        return entries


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
