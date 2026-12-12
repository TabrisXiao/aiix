"""The orchestrator's workspace: its folder layout and integrated configuration.

The workspace is a local folder the orchestrator uses to store everything it owns.
It is established once, at startup, by a `request.workspace.init` event carrying the
folder path — see `Orchestrator._handle_workspace_init`.

The frontend prepares `config.json` **before** starting the backend, then the
orchestrator only *reads* it on init. It provides the folder subtree the backend
owns at runtime inside the given path::

    <workspace>/
      config.json   # written by the frontend before init; the backend only reads it
      temp/         # artifacts not owned by a session
      sessions/
        <session_id>/
          session.json  # one self-contained session record
          temp/         # flat artifact directories owned by this session
      profiles/     # cross-session user profile records
      memory.json   # default memory file shared by every session

Sessions are self-contained — each session file carries its agents and each
agent's messages and run history — so there is no separate agent, message, or
run store.

Configuration
-------------
`config.json` is an **integrated** file shared by the whole application. The frontend
writes it up front, combining the backend's own default `core` section — obtained
from `default_core_config()`, the tool this module provides for exactly that — with
the frontend's own sections (`cli`, `secrets`). The orchestrator never writes it; on
init it just reads `core`.

Resolution layers the shipped defaults under the workspace file, so a `config.json`
that sets only one key keeps every other default:

1. the bundled `aiix/config/default_config.json` (`core` section)
2. `<workspace>/config.json` (`core` section), when present and readable
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from importlib import resources
from pathlib import Path
from typing import Any

BUNDLED_CONFIG_PACKAGE = "aiix.config"
BUNDLED_CONFIG_RESOURCE = "default_config.json"

CONFIG_FILENAME = "config.json"
TEMP_DIRNAME = "temp"
SESSIONS_DIRNAME = "sessions"
PROFILES_DIRNAME = "profiles"
MODULES_DIRNAME = "modules"
MODULE_DATA_DIRNAME = "module_data"


class WorkspaceError(RuntimeError):
    """Raised when the workspace cannot be created or read."""


@dataclass(slots=True, frozen=True)
class Workspace:
    """One resolved workspace folder and the paths inside it."""

    root: Path

    @property
    def config_path(self) -> Path:
        """Return the integrated config file path (written by the user/frontend)."""

        return self.root / CONFIG_FILENAME

    @property
    def temp_dir(self) -> Path:
        """Return the reserved root for artifacts not owned by a session."""

        return self.root / TEMP_DIRNAME

    @property
    def sessions_dir(self) -> Path:
        """Return the folder holding one self-contained directory per session."""

        return self.root / SESSIONS_DIRNAME

    @property
    def profiles_dir(self) -> Path:
        """Return the cross-session user-profile folder."""

        return self.root / PROFILES_DIRNAME

    @property
    def modules_dir(self) -> Path:
        """Return the folder holding installed external module code."""

        return self.root / MODULES_DIRNAME

    @property
    def module_data_dir(self) -> Path:
        """Return the persistent private-data root for enabled modules."""

        return self.root / MODULE_DATA_DIRNAME

    def to_dict(self) -> dict[str, str]:
        """Return the resolved paths for reporting back to a frontend."""

        return {
            "root": str(self.root),
            "config_path": str(self.config_path),
            "temp_dir": str(self.temp_dir),
            "sessions_dir": str(self.sessions_dir),
            "profiles_dir": str(self.profiles_dir),
            "modules_dir": str(self.modules_dir),
            "module_data_dir": str(self.module_data_dir),
        }


def bundled_config() -> dict[str, Any]:
    """Return the shipped default configuration as a mapping."""

    try:
        raw = (
            resources.files(BUNDLED_CONFIG_PACKAGE)
            .joinpath(BUNDLED_CONFIG_RESOURCE)
            .read_text(encoding="utf-8")
        )
    except (FileNotFoundError, OSError, ModuleNotFoundError) as exc:
        raise WorkspaceError(f"Could not read the bundled default config: {exc}") from exc
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise WorkspaceError(f"Bundled default config is not valid JSON: {exc}") from exc
    return parsed if isinstance(parsed, dict) else {}


def default_core_config() -> dict[str, Any]:
    """Return the backend's default `core` config section.

    This is the tool the frontend uses to prepare `config.json` before starting the
    backend: it writes this `core` section (alongside its own) so the orchestrator
    has a config to load on init. The orchestrator itself never writes the file.
    """

    return _as_dict(bundled_config().get("core"))


def initialize_workspace(path: str | Path) -> Workspace:
    """Create the workspace runtime folders at `path` and return it.

    `config.json` is written by the frontend before init (see `default_core_config`),
    so this only creates the folder subtree the backend owns at runtime. Raises
    `WorkspaceError` when the folders cannot be created.
    """

    if not str(path).strip():
        raise WorkspaceError("A workspace path is required.")

    workspace = Workspace(root=Path(path).expanduser())
    try:
        for folder in (
            workspace.root,
            workspace.temp_dir,
            workspace.sessions_dir,
            workspace.profiles_dir,
            workspace.modules_dir,
            workspace.module_data_dir,
        ):
            folder.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise WorkspaceError(f"Could not create workspace at '{workspace.root}': {exc}") from exc

    return workspace


def upgrade_core_settings(settings: dict[str, Any]) -> dict[str, Any]:
    """Move old class settings before merging defaults or writing updated config."""
    values = dict(settings)
    engine = dict(_as_dict(values.get("engine")))
    topic = dict(_as_dict(engine.get("topic_context_engine")))
    if "topic_memory_max_items" in topic:
        legacy = {"topic_memory_max_items": topic.pop("topic_memory_max_items")}
        engine["topic_context_engine"] = topic
        values["engine"] = engine
        values = _merge({"modules": {"memory": {"settings": legacy}}}, values)
    old = values.pop("memory", None)
    if isinstance(old, dict):
        values = _merge({"modules": {"memory": {"settings": old}}}, values)
    return values


def load_core_config(workspace: Workspace) -> dict[str, Any]:
    """Return the orchestrator's `core` settings for one workspace.

    The shipped defaults are layered under the workspace file, so a partial
    `config.json` keeps every default it does not mention. A missing or unreadable
    workspace config is not an error — the bundled defaults are used.
    """

    core = _as_dict(bundled_config().get("core"))

    file_config = _read_json(workspace.config_path)
    if file_config is not None:
        core = _merge(core, upgrade_core_settings(_as_dict(file_config.get("core"))))
    return core


def _read_json(path: Path) -> dict[str, Any] | None:
    """Read one JSON file, returning None when absent or unreadable."""

    try:
        raw = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _as_dict(value: Any) -> dict[str, Any]:
    """Return `value` as a dict, or an empty dict when it is not one."""

    return dict(value) if isinstance(value, dict) else {}


def _merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    """Return `base` with `override` layered on top, merging nested mappings."""

    merged = dict(base)
    for key, value in override.items():
        current = merged.get(key)
        if isinstance(current, dict) and isinstance(value, dict):
            merged[key] = _merge(current, value)
        else:
            merged[key] = value
    return merged
