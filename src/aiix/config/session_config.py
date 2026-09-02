"""Session configuration loading and normalization helpers."""

from __future__ import annotations

import json
from importlib import resources
from typing import Any

from aiix.config.models import ModelCatalog
from aiix.config.agent_areas import AgentAreaRegistry
from aiix.security.secret_store import SecretStore

PERSISTED_CONFIG_KEYS = {
    "model",
    "credential_name",
    "agent_area",
    "instruction_prompt",
    "enable_session_memory",
    "enable_user_profile_memory",
    "enable_long_term_memory",
    "max_iterations",
    "engine",
}

# Which engine runs a session's turns. The runtime *kind* stays `agent` either way;
# this selects the engine class the `AgentRuntimeModule` wrapper hosts. Each name is
# also the key of that engine's settings section under `core.engine`. The engine is
# fixed at session creation and changing it is a deliberate, explicit action.
NORMAL_ENGINE = "normal_engine"
TOPIC_CONTEXT_ENGINE = "topic_context_engine"
AGENT_ENGINES = frozenset({NORMAL_ENGINE, TOPIC_CONTEXT_ENGINE})

LEGACY_AREA_NAMES = {
    "general_assistant": "general",
    "coding_assistant": "software_engineering",
    "coding_engineer": "software_engineering",
    "coding": "software_engineering",
    "research_assistant": "research",
    "task_execution_assistant": "local_operations",
}


class SessionConfigurationError(ValueError):
    """Raised when session configuration is invalid."""


class SessionConfigManager:
    """Load, merge, validate, and sanitize session configuration.

    The manager keeps one clear rule: UI may send transient secret values such
    as `api_key`, but only safe configuration fields are persisted on the
    session record.
    """

    def __init__(
        self,
        secret_store: SecretStore,
        area_registry: AgentAreaRegistry | None = None,
        agent_defaults: dict[str, Any] | None = None,
        model_catalog: ModelCatalog | None = None,
    ) -> None:
        """Store the secret manager and the workspace's agent defaults.

        `agent_defaults` is the `core.agent` section of the workspace's integrated
        config (already layered over the shipped defaults by the workspace loader).
        When omitted, the bundled defaults are read directly so a runtime built
        without a workspace still resolves sessions.
        """

        self._secret_store = secret_store
        self._area_registry = area_registry or AgentAreaRegistry()
        self._agent_defaults = dict(agent_defaults) if agent_defaults else None
        self._model_catalog = model_catalog or self._load_bundled_model_catalog()

    @staticmethod
    def _load_bundled_model_catalog() -> ModelCatalog:
        """Load the required canonical model catalog from bundled defaults."""

        resource = resources.files("aiix.config").joinpath("default_config.json")
        with resource.open("r", encoding="utf-8") as handle:
            bundled = json.load(handle)
        core = bundled.get("core") if isinstance(bundled, dict) else {}
        models = core.get("models") if isinstance(core, dict) else {}
        return ModelCatalog(models if isinstance(models, dict) else {})

    def load_default_config(self) -> dict[str, Any]:
        """Return the default session config for this workspace."""

        if self._agent_defaults is not None:
            return dict(self._agent_defaults)

        resource = resources.files("aiix.config").joinpath("default_config.json")
        with resource.open("r", encoding="utf-8") as handle:
            bundled = json.load(handle)
        core = bundled.get("core") if isinstance(bundled, dict) else {}
        agent = core.get("agent") if isinstance(core, dict) else {}
        return dict(agent) if isinstance(agent, dict) else {}

    def resolve_config(
        self,
        override: dict[str, Any] | None = None,
        base_config: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Merge config sources and return the persisted safe config.

        Merge order is:
        1. bundled default config
        2. existing session config if present
        3. UI or caller override
        """

        default_config = self._normalize_legacy_config(self.load_default_config())
        merged: dict[str, Any] = dict(default_config)
        if base_config:
            normalized_base = self._normalize_legacy_config(base_config)
            merged.update(
                {key: value for key, value in normalized_base.items() if key in PERSISTED_CONFIG_KEYS}
            )

        if override:
            if not isinstance(override, dict):
                raise SessionConfigurationError("Session config override must be an object.")
            normalized_override = self._normalize_legacy_config(override)
            merged.update(
                {
                    key: value
                    for key, value in normalized_override.items()
                    if key in PERSISTED_CONFIG_KEYS
                }
            )

        merged["model"] = str(merged.get("model", default_config["model"])).strip()
        if not merged["model"]:
            raise SessionConfigurationError("Session config 'model' must be a non-empty string.")
        try:
            model_backend = self._model_catalog.require(merged["model"])
        except ValueError as exc:
            raise SessionConfigurationError(str(exc)) from exc
        merged["credential_name"] = model_backend.credential_name
        if override:
            self._apply_transient_secret_updates(merged, override)
        # Triage owns this: it is written by `apply_triage_result` once the first
        # message is classified, and read back to know the session already is. There
        # is deliberately no workspace default for it, so an unclassified session
        # resolves to "" and triage runs.
        agent_area = merged.get("agent_area", default_config.get("agent_area", ""))
        if agent_area is None:
            agent_area = ""
        if not isinstance(agent_area, str):
            raise SessionConfigurationError("Session config 'agent_area' must be a string.")
        merged["agent_area"] = self.normalize_area_name(agent_area)
        if merged["agent_area"]:
            try:
                self._area_registry.get_area(merged["agent_area"])
            except ValueError as exc:
                raise SessionConfigurationError(str(exc)) from exc

        # A *path*, not prose. It is stored verbatim and resolved when the context is
        # built, because a relative path is resolved against the agent's workspace,
        # which this layer does not know. An empty value means "no extra instruction".
        instruction_prompt = merged.get(
            "instruction_prompt", default_config.get("instruction_prompt", "")
        )
        if instruction_prompt is None:
            instruction_prompt = ""
        if not isinstance(instruction_prompt, str):
            raise SessionConfigurationError(
                "Session config 'instruction_prompt' must be a path string."
            )
        merged["instruction_prompt"] = instruction_prompt.strip()

        merged["enable_session_memory"] = self._coerce_boolean_config(
            name="enable_session_memory",
            value=merged.get(
                "enable_session_memory",
                default_config.get("enable_session_memory", True),
            ),
        )
        merged["enable_user_profile_memory"] = self._coerce_boolean_config(
            name="enable_user_profile_memory",
            value=merged.get(
                "enable_user_profile_memory",
                default_config.get("enable_user_profile_memory", False),
            ),
        )
        merged["enable_long_term_memory"] = self._coerce_boolean_config(
            name="enable_long_term_memory",
            value=merged.get(
                "enable_long_term_memory",
                default_config.get("enable_long_term_memory", False),
            ),
        )

        merged["engine"] = self._resolve_engine(merged, default_config)

        try:
            max_iterations = int(merged.get("max_iterations", default_config["max_iterations"]))
        except (TypeError, ValueError) as exc:
            raise SessionConfigurationError("Session config 'max_iterations' must be an integer.") from exc
        if max_iterations < 1:
            raise SessionConfigurationError("Session config 'max_iterations' must be at least 1.")
        merged["max_iterations"] = max_iterations

        return {key: merged[key] for key in PERSISTED_CONFIG_KEYS}

    @staticmethod
    def _resolve_engine(
        merged: dict[str, Any],
        default_config: dict[str, Any],
    ) -> str:
        """Resolve which engine runs this session's turns.

        `core.agent.engine` is the workspace default and an explicit value from the
        caller or from a session that already stored one wins over it. There is no
        separate opt-in flag: naming the engine *is* the choice.
        """

        raw_engine = merged.get("engine", default_config.get("engine"))
        if raw_engine is None or (isinstance(raw_engine, str) and not raw_engine.strip()):
            return NORMAL_ENGINE
        if not isinstance(raw_engine, str):
            raise SessionConfigurationError(
                "Session config 'engine' must be a string."
            )
        engine = raw_engine.strip()
        if engine not in AGENT_ENGINES:
            raise SessionConfigurationError(
                "Session config 'engine' must be one of: "
                + ", ".join(sorted(AGENT_ENGINES))
            )
        return engine

    @staticmethod
    def normalize_area_name(value: str) -> str:
        """Normalize one persisted legacy specialization name."""

        normalized = str(value).strip()
        return LEGACY_AREA_NAMES.get(normalized, normalized)

    @classmethod
    def _normalize_legacy_config(cls, config: dict[str, Any]) -> dict[str, Any]:
        """Translate old persisted config keys without retaining dual schemas."""

        normalized = dict(config)
        if "agent_area" not in normalized and "agent_category" in normalized:
            normalized["agent_area"] = normalized["agent_category"]
        normalized.pop("agent_category", None)
        normalized.pop("instruction_names", None)
        raw_area = normalized.get("agent_area")
        if isinstance(raw_area, str):
            normalized["agent_area"] = cls.normalize_area_name(raw_area)
        return normalized

    def resolve_agent_properties(
        self,
        agent_config: dict[str, Any],
        *,
        workspace: str,
        appended_message: str | None = None,
    ) -> dict[str, Any]:
        """Resolve the runtime model properties for one agent."""

        model = str(agent_config.get("model", "")).strip()
        backend = self._model_catalog.require(model)
        return {
            "workspace": workspace,
            "model": model,
            "adapter_type": backend.adapter_type,
            "credential_name": backend.credential_name,
            "appended_message": appended_message,
        }

    def _apply_transient_secret_updates(
        self,
        merged_config: dict[str, Any],
        override: dict[str, Any],
    ) -> None:
        """Apply transient secret fields without persisting them.

        The UI may pass a raw `api_key` inside session config. The key is moved
        into the in-memory secret store and is intentionally excluded from the
        returned persisted config.
        """

        if "api_key" not in override:
            return

        model_name = str(
            override.get("model")
            or merged_config.get("model")
            or self.load_default_config().get("model", "")
        ).strip()
        model_backend = self._model_catalog.require(model_name)
        credential_name = model_backend.credential_name
        api_key = override.get("api_key")

        if isinstance(api_key, str) and api_key.strip():
            self._secret_store.set_secret(credential_name, api_key.strip())
            return

        self._secret_store.clear_secret(credential_name)

    def _coerce_boolean_config(self, name: str, value: Any) -> bool:
        """Validate one boolean config field."""

        if isinstance(value, bool):
            return value
        raise SessionConfigurationError(f"Session config '{name}' must be a boolean.")
