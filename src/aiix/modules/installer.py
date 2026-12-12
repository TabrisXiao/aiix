"""Install and configure external AIIX modules in one removable workspace folder."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from aiix.modules.manager import (
    INSTALL_RECORD,
    MODULE_API_VERSION,
    MODULE_DATA_DIRNAME,
    MODULE_ID_PATTERN,
    ModuleError,
    discover_descriptors,
)


@dataclass(slots=True, frozen=True)
class ModuleSource:
    module_id: str
    version: str
    module_api: str
    requires_aiix: str
    entrypoint: str
    source_root: Path
    packaging: str


class ModuleInstaller:
    """Manage external module code and activation for one AIIX workspace."""

    def __init__(self, workspace: Path, *, official_root: Path | None = None) -> None:
        self.workspace = workspace.expanduser().resolve()
        self.official_root = official_root
        self.modules_root = self.workspace / "modules"
        self.data_root = self.workspace / MODULE_DATA_DIRNAME
        self.config_path = self.workspace / "config.json"

    def install(self, source: Path, *, upgrade: bool = False) -> dict[str, object]:
        """Stage, validate, and atomically install one folder or Python package."""

        source_spec = self.inspect_source(source)
        official_ids = {
            descriptor.module_id
            for descriptor in discover_descriptors(
                official_root=self.official_root,
                external_root=self.modules_root,
            )
            if descriptor.source == "official"
        }
        if source_spec.module_id in official_ids:
            raise ModuleError(
                f"External module '{source_spec.module_id}' conflicts with an official module."
            )
        self.modules_root.mkdir(parents=True, exist_ok=True)
        target = self._module_path(source_spec.module_id)
        if target.exists() and not upgrade:
            raise ModuleError(
                f"Module '{source_spec.module_id}' is already installed; use --upgrade."
            )

        staging = Path(
            tempfile.mkdtemp(
                prefix=f".{source_spec.module_id}.staging.",
                dir=self.modules_root,
            )
        )
        backup: Path | None = None
        try:
            if source_spec.packaging == "folder":
                self._copy_folder(source_spec.source_root, staging / "bundle")
            else:
                self._pip_install(source_spec.source_root, staging / "site-packages")
            record = {
                "schema_version": 1,
                "id": source_spec.module_id,
                "version": source_spec.version,
                "module_api": source_spec.module_api,
                "requires_aiix": source_spec.requires_aiix,
                "entrypoint": source_spec.entrypoint,
                "packaging": source_spec.packaging,
                "installed_from": str(source_spec.source_root),
                "files": _hash_files(staging),
            }
            staging.joinpath(INSTALL_RECORD).write_text(
                json.dumps(record, indent=2, ensure_ascii=True) + "\n",
                encoding="utf-8",
            )
            if target.exists():
                backup = target.with_name(f".{target.name}.backup.{os.getpid()}")
                if backup.exists():
                    self._remove_tree(backup)
                os.replace(target, backup)
            os.replace(staging, target)
            if backup is not None:
                self._remove_tree(backup)
            return dict(record)
        except BaseException:
            if backup is not None and backup.exists() and not target.exists():
                os.replace(backup, target)
            raise
        finally:
            if staging.exists():
                self._remove_tree(staging)

    def inspect_source(self, source: Path) -> ModuleSource:
        root = source.expanduser().resolve()
        if not root.is_dir():
            raise ModuleError("Module installation source must be a directory.")
        manifest = root / "aiix-module.toml"
        pyproject = root / "pyproject.toml"
        if manifest.is_file():
            payload = _read_toml(manifest)
            raw = payload.get("module", payload)
            if not isinstance(raw, dict):
                raise ModuleError("aiix-module.toml must contain a module table.")
            return _source_from_mapping(root, raw, packaging="folder")
        if pyproject.is_file():
            payload = _read_toml(pyproject)
            tool = payload.get("tool", {})
            aiix = tool.get("aiix", {}) if isinstance(tool, dict) else {}
            raw = aiix.get("module", {}) if isinstance(aiix, dict) else {}
            if not isinstance(raw, dict) or not raw:
                raise ModuleError("pyproject.toml has no [tool.aiix.module] table.")
            project = payload.get("project", {})
            project = project if isinstance(project, dict) else {}
            module_id = str(_field(raw, "id", default="")).strip().lower()
            entrypoint = str(_field(raw, "entrypoint", default="")).strip()
            if not entrypoint:
                entry_points = project.get("entry-points", {})
                group = (
                    entry_points.get("aiix.modules", {})
                    if isinstance(entry_points, dict)
                    else {}
                )
                if isinstance(group, dict):
                    entrypoint = str(group.get(module_id, "")).strip()
            merged = dict(raw)
            merged["id"] = module_id
            merged["entrypoint"] = entrypoint
            merged.setdefault("version", project.get("version", "0"))
            return _source_from_mapping(root, merged, packaging="python")
        raise ModuleError(
            "Module source requires aiix-module.toml or [tool.aiix.module] in pyproject.toml."
        )

    def list(self) -> list[dict[str, object]]:
        enabled = self._configured_modules()
        return [
            descriptor.to_dict(enabled=bool(enabled.get(descriptor.module_id, {}).get("enabled")))
            for descriptor in discover_descriptors(
                official_root=self.official_root,
                external_root=self.modules_root,
            )
        ]

    def enable(self, module_id: str) -> dict[str, object]:
        normalized = self._require_known_id(module_id)
        config = self._read_or_create_config()
        modules = _modules_section(config)
        item = modules.setdefault(normalized, {})
        if not isinstance(item, dict):
            item = {}
            modules[normalized] = item
        item["enabled"] = True
        item.setdefault("settings", {})
        self._write_config(config)
        return {"id": normalized, "enabled": True, "restart_required": True}

    def disable(self, module_id: str) -> dict[str, object]:
        normalized = _normalize_id(module_id)
        config = self._read_or_create_config()
        modules = _modules_section(config)
        item = modules.setdefault(normalized, {})
        if not isinstance(item, dict):
            item = {}
            modules[normalized] = item
        item["enabled"] = False
        item.setdefault("settings", {})
        self._write_config(config)
        return {"id": normalized, "enabled": False, "restart_required": True}

    def uninstall(
        self,
        module_id: str,
        *,
        disable: bool = False,
        purge_data: bool = False,
    ) -> dict[str, object]:
        normalized = _normalize_id(module_id)
        descriptors = {
            descriptor.module_id: descriptor
            for descriptor in discover_descriptors(
                official_root=self.official_root,
                external_root=self.modules_root,
            )
        }
        descriptor = descriptors.get(normalized)
        if descriptor is None:
            raise ModuleError(f"Module '{normalized}' is not installed.")
        if descriptor.source == "official":
            raise ModuleError("Official modules can be disabled but not uninstalled.")
        enabled = bool(
            self._configured_modules().get(normalized, {}).get("enabled", False)
        )
        if enabled and not disable:
            raise ModuleError(
                f"Module '{normalized}' is enabled; pass --disable before uninstalling."
            )
        if enabled:
            self.disable(normalized)
        target = self._module_path(normalized)
        self._remove_tree(target)
        data_removed = False
        if purge_data:
            data = self._data_path(normalized)
            if data.exists():
                self._remove_tree(data)
                data_removed = True
        return {
            "id": normalized,
            "uninstalled": True,
            "data_removed": data_removed,
            "restart_required": True,
        }

    def doctor(self) -> dict[str, object]:
        problems: list[str] = []
        try:
            catalog = self.list()
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "problems": [str(exc)], "modules": []}
        configured = self._configured_modules()
        available = {str(item["id"]) for item in catalog}
        for module_id, item in configured.items():
            if bool(item.get("enabled")) and module_id not in available:
                problems.append(f"Enabled module '{module_id}' is unavailable.")
        return {"ok": not problems, "problems": problems, "modules": catalog}

    def _require_known_id(self, module_id: str) -> str:
        normalized = _normalize_id(module_id)
        known = {str(item["id"]) for item in self.list()}
        if normalized not in known:
            raise ModuleError(f"Unknown module: {normalized}")
        return normalized

    def _configured_modules(self) -> dict[str, dict[str, Any]]:
        from aiix.orchestration.workspace import Workspace, load_core_config

        modules = load_core_config(Workspace(self.workspace)).get("modules", {})
        return {
            str(key): dict(value)
            for key, value in modules.items()
            if isinstance(key, str) and isinstance(value, dict)
        } if isinstance(modules, dict) else {}

    def _read_or_create_config(self) -> dict[str, Any]:
        from aiix_interface.config import InterfaceConfig

        interface_config = InterfaceConfig.default(workspace=self.workspace)
        interface_config.ensure_workspace()
        try:
            parsed = json.loads(self.config_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ModuleError(f"Workspace config is invalid: {self.config_path}") from exc
        if not isinstance(parsed, dict):
            raise ModuleError("Workspace config root must be an object.")
        if isinstance(parsed.get("core"), dict):
            from aiix.orchestration.workspace import upgrade_core_settings
            parsed["core"] = upgrade_core_settings(parsed["core"])
        return parsed

    def _write_config(self, payload: dict[str, Any]) -> None:
        self.config_path.parent.mkdir(parents=True, exist_ok=True)
        temporary: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=self.config_path.parent,
                prefix=f".{self.config_path.name}.",
                suffix=".tmp",
                delete=False,
            ) as handle:
                json.dump(payload, handle, indent=2, ensure_ascii=True)
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
                temporary = Path(handle.name)
            os.replace(temporary, self.config_path)
        finally:
            if temporary is not None and temporary.exists():
                temporary.unlink(missing_ok=True)

    def _module_path(self, module_id: str) -> Path:
        path = (self.modules_root / module_id).resolve()
        if path.parent != self.modules_root.resolve():
            raise ModuleError("Module id escapes the modules directory.")
        return path

    def _data_path(self, module_id: str) -> Path:
        path = (self.data_root / module_id).resolve()
        if path.parent != self.data_root.resolve():
            raise ModuleError("Module id escapes the module data directory.")
        return path

    def _copy_folder(self, source: Path, destination: Path) -> None:
        symlinks = [path for path in source.rglob("*") if path.is_symlink()]
        if symlinks:
            raise ModuleError("Folder modules may not contain symbolic links.")
        shutil.copytree(
            source,
            destination,
            ignore=shutil.ignore_patterns(".git", "__pycache__", "*.pyc"),
        )

    def _pip_install(self, source: Path, destination: Path) -> None:
        destination.mkdir(parents=True, exist_ok=True)
        completed = subprocess.run(
            [
                sys.executable,
                "-m",
                "pip",
                "install",
                "--disable-pip-version-check",
                "--target",
                str(destination),
                str(source),
            ],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            check=False,
        )
        if completed.returncode != 0:
            detail = (completed.stderr or completed.stdout).strip()
            raise ModuleError(f"Python package installation failed: {detail}")

    def _remove_tree(self, path: Path) -> None:
        resolved = path.resolve()
        allowed_roots = {self.modules_root.resolve(), self.data_root.resolve()}
        if resolved.parent not in allowed_roots:
            raise ModuleError(f"Refusing to remove path outside module roots: {resolved}")
        shutil.rmtree(resolved)


def _source_from_mapping(
    root: Path,
    raw: dict[str, Any],
    *,
    packaging: str,
) -> ModuleSource:
    module_id = _normalize_id(str(_field(raw, "id", default="")))
    module_api = str(_field(raw, "module_api", "api_version", default="")).strip()
    if module_api != MODULE_API_VERSION:
        raise ModuleError(
            f"Module '{module_id}' declares module API {module_api or '(missing)'}; "
            f"expected {MODULE_API_VERSION}."
        )
    entrypoint = str(_field(raw, "entrypoint", default="")).strip()
    if ":" not in entrypoint:
        raise ModuleError("Module entrypoint must use 'module-or-file:symbol'.")
    return ModuleSource(
        module_id=module_id,
        version=str(_field(raw, "version", default="0")).strip() or "0",
        module_api=module_api,
        requires_aiix=str(_field(raw, "requires_aiix", default="")).strip(),
        entrypoint=entrypoint,
        source_root=root,
        packaging=packaging,
    )


def _field(raw: dict[str, Any], *names: str, default: Any = None) -> Any:
    for name in names:
        for candidate in (name, name.replace("_", "-")):
            if candidate in raw:
                return raw[candidate]
    return default


def _normalize_id(value: str) -> str:
    normalized = value.strip().lower()
    if not MODULE_ID_PATTERN.fullmatch(normalized):
        raise ModuleError(
            "Module id must start with a letter and contain only lowercase letters, "
            "numbers, and '_'."
        )
    return normalized


def _read_toml(path: Path) -> dict[str, Any]:
    try:
        with path.open("rb") as handle:
            payload = tomllib.load(handle)
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise ModuleError(f"Could not read module metadata at '{path}': {exc}") from exc
    return payload if isinstance(payload, dict) else {}


def _hash_files(root: Path) -> dict[str, str]:
    hashes: dict[str, str] = {}
    for path in sorted(item for item in root.rglob("*") if item.is_file()):
        hashes[path.relative_to(root).as_posix()] = hashlib.sha256(path.read_bytes()).hexdigest()
    return hashes


def _modules_section(config: dict[str, Any]) -> dict[str, Any]:
    core = config.setdefault("core", {})
    if not isinstance(core, dict):
        raise ModuleError("Workspace config core section must be an object.")
    modules = core.setdefault("modules", {})
    if not isinstance(modules, dict):
        raise ModuleError("Workspace config core.modules section must be an object.")
    return modules
