"""Session configuration loading and normalization helpers."""

from __future__ import annotations

import json
from importlib import resources
from typing import Any

from aiix.config.models import ModelCatalog
from aiix.config.prompt_collection import PromptCollection
from aiix.security.secret_store import SecretStore

PERSISTED_CONFIG_KEYS = {
    "model",
    "credential_name",
    "agent_category",
    "instruction_names",
    "user_system_prompt",
    "enable_session_memory",
    "enable_user_profile_memory",
    "enable_long_term_memory",
    "max_iterations",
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
        prompt_collection: PromptCollection | None = None,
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
        self._prompt_collection = prompt_collection or PromptCollection()
        self._agent_defaults = dict(agent_defaults) if agent_defaults else None
        self._model_catalog = model_catalog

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

        default_config = self.load_default_config()
        merged: dict[str, Any] = dict(default_config)
        if base_config:
            merged.update({key: value for key, value in base_config.items() if key in PERSISTED_CONFIG_KEYS})

        if override:
            if not isinstance(override, dict):
                raise SessionConfigurationError("Session config override must be an object.")
            merged.update({key: value for key, value in override.items() if key in PERSISTED_CONFIG_KEYS})

        merged["model"] = str(merged.get("model", default_config["model"])).strip()
        if not merged["model"]:
            raise SessionConfigurationError("Session config 'model' must be a non-empty string.")
        if self._model_catalog is not None:
            try:
                model_backend = self._model_catalog.require(merged["model"])
            except ValueError as exc:
                raise SessionConfigurationError(str(exc)) from exc
            # The model catalog is authoritative for provider credentials. Keeping
            # the resolved name in the safe session config preserves the existing
            # gateway/subagent boundary without duplicating it in core.agent.
            merged["credential_name"] = model_backend.credential_name
        else:
            fallback_credential = default_config.get("credential_name", "openai_api_key")
            merged["credential_name"] = str(
                merged.get("credential_name", fallback_credential)
            )
        if override:
            self._apply_transient_secret_updates(merged, override)
        agent_category = merged.get("agent_category", default_config.get("agent_category", ""))
        if agent_category is None:
            agent_category = ""
        if not isinstance(agent_category, str):
            raise SessionConfigurationError("Session config 'agent_category' must be a string.")
        merged["agent_category"] = agent_category.strip()
        instruction_names = merged.get("instruction_names", default_config["instruction_names"])
        if not isinstance(instruction_names, list) or not all(
            isinstance(item, str) and item.strip() for item in instruction_names
        ):
            raise SessionConfigurationError(
                "Session config 'instruction_names' must be a list of non-empty strings."
            )
        for instruction_name in instruction_names:
            self._prompt_collection.load_prompt(instruction_name)
        merged["instruction_names"] = [item.strip() for item in instruction_names]
        if override and "instruction_names" in override and "agent_category" not in override:
            merged["agent_category"] = "custom"

        user_system_prompt = merged.get("user_system_prompt", default_config.get("user_system_prompt", ""))
        if user_system_prompt is None:
            user_system_prompt = ""
        if not isinstance(user_system_prompt, str):
            raise SessionConfigurationError("Session config 'user_system_prompt' must be a string.")
        merged["user_system_prompt"] = user_system_prompt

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

        try:
            max_iterations = int(merged.get("max_iterations", default_config["max_iterations"]))
        except (TypeError, ValueError) as exc:
            raise SessionConfigurationError("Session config 'max_iterations' must be an integer.") from exc
        if max_iterations < 1:
            raise SessionConfigurationError("Session config 'max_iterations' must be at least 1.")
        merged["max_iterations"] = max_iterations

        return {key: merged[key] for key in PERSISTED_CONFIG_KEYS}

    def resolve_agent_properties(
        self,
        agent_config: dict[str, Any],
        *,
        workspace: str,
        appended_message: str | None = None,
    ) -> dict[str, Any]:
        """Resolve the first-class model properties stored on one agent."""

        model = str(agent_config.get("model", "")).strip()
        backend = self._model_catalog.get(model) if self._model_catalog else None
        return {
            "workspace": workspace,
            "model": model,
            "adapter_type": (
                backend.adapter_type
                if backend is not None
                else str(agent_config.get("adapter_type", "")).strip().lower()
            ),
            "credential_name": (
                backend.credential_name
                if backend is not None
                else str(agent_config.get("credential_name", "")).strip()
            ),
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
        model_backend = self._model_catalog.get(model_name) if self._model_catalog else None
        credential_name = str(
            (model_backend.credential_name if model_backend else None)
            or override.get("credential_name")
            or merged_config.get("credential_name")
            or self.load_default_config().get("credential_name")
            or "openai_api_key"
        )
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
