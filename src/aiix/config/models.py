"""Model catalog parsing and lookup for workspace configuration."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


class ModelCatalogError(ValueError):
    """Raised when the configured model catalog is invalid."""


@dataclass(slots=True, frozen=True)
class ModelBackendConfig:
    """The backend adapter and credential used by one selectable model.

    `context_window` is the model's total context limit in tokens, when known. It
    only sizes the context-usage display; nothing truncates against it.
    """

    name: str
    adapter_type: str
    credential_name: str
    context_window: int | None = None

    def to_dict(self) -> dict[str, Any]:
        """Return the public, serializable model configuration."""

        payload: dict[str, Any] = {
            "adapter_type": self.adapter_type,
            "credential_name": self.credential_name,
        }
        if self.context_window is not None:
            payload["context_window"] = self.context_window
        return payload


class ModelCatalog:
    """Hold the ordered model-name to backend-configuration mapping."""

    def __init__(self, models: dict[str, Any] | None) -> None:
        self._models: dict[str, ModelBackendConfig] = {}
        for raw_name, raw_config in (models or {}).items():
            name = str(raw_name).strip()
            if not name:
                raise ModelCatalogError("Model names must be non-empty strings.")
            if not isinstance(raw_config, dict):
                raise ModelCatalogError(f"Configuration for model '{name}' must be an object.")
            adapter_type = str(raw_config.get("adapter_type", "")).strip().lower()
            credential_name = str(raw_config.get("credential_name", "")).strip()
            if not adapter_type:
                raise ModelCatalogError(f"Model '{name}' requires an adapter_type.")
            if not credential_name:
                raise ModelCatalogError(f"Model '{name}' requires a credential_name.")
            context_window = raw_config.get("context_window")
            if context_window is not None and (
                isinstance(context_window, bool)
                or not isinstance(context_window, int)
                or context_window <= 0
            ):
                raise ModelCatalogError(
                    f"Model '{name}' context_window must be a positive integer."
                )
            self._models[name] = ModelBackendConfig(
                name=name,
                adapter_type=adapter_type,
                credential_name=credential_name,
                context_window=context_window,
            )

    def names(self) -> list[str]:
        """Return available model names in configuration order."""

        return list(self._models)

    def get(self, name: str) -> ModelBackendConfig | None:
        """Return one model backend config, or None when it is unavailable."""

        return self._models.get(name)

    def require(self, name: str) -> ModelBackendConfig:
        """Return one model backend config or raise a user-facing error."""

        config = self.get(name)
        if config is None:
            available = ", ".join(self.names()) or "(none configured)"
            raise ModelCatalogError(
                f"Model '{name}' is not configured. Available models: {available}."
            )
        return config

    def context_window(self, name: str) -> int | None:
        """Return one model's context limit in tokens, or None when unknown."""

        config = self.get(name)
        return config.context_window if config is not None else None

    def to_dict(self) -> dict[str, dict[str, Any]]:
        """Return a copy suitable for configuration/reporting surfaces."""

        return {name: config.to_dict() for name, config in self._models.items()}
