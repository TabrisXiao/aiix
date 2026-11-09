"""In-memory secret store for the aiix prototype."""

from __future__ import annotations

import os
from typing import Protocol

# Default logical name for the primary model-provider API key. This matches the
# `credential_name` in the bundled default session config.
DEFAULT_SECRET_NAME = "openai_api_key"

# Map logical secret names to the environment variables the backend may load them
# from when a client asks it to load whatever key is already available.
SECRET_ENVIRONMENT_VARIABLES = {
    "openai_api_key": "OPENAI_API_KEY",
    "claude_api_key": "ANTHROPIC_API_KEY",
    "brave_search_api_key": "BRAVE_SEARCH_API_KEY",
    # Organization admin keys: read-only cost reports, never model calls.
    "openai_admin_api_key": "OPENAI_ADMIN_KEY",
    "claude_admin_api_key": "ANTHROPIC_ADMIN_KEY",
}


class SecretStore(Protocol):
    """Define the secret-management interface used by runtime integrations.

    This boundary keeps modules like the model gateway independent from how
    secrets are held today, which makes it easier to swap to secure OS storage
    later without changing higher-level application code.
    """

    def set_secret(self, name: str, value: str) -> None:
        """Store a secret value under a stable logical name."""

    def get_secret(self, name: str) -> str | None:
        """Return a secret value if it is currently available."""

    def has_secret(self, name: str) -> bool:
        """Report whether a secret is present without exposing the value."""

    def get_masked_secret(self, name: str) -> str | None:
        """Return a masked view of a secret for status displays."""

    def clear_secret(self, name: str) -> None:
        """Remove a stored secret value."""


class InMemorySecretStore:
    """Keep secrets available only for the current process lifetime.

    This is the recommended prototype implementation because it keeps API keys
    available to the runtime without writing them to normal storage.
    """

    def __init__(self) -> None:
        """Initialize the internal secret dictionary."""

        self._secrets: dict[str, str] = {}

    def set_secret(self, name: str, value: str) -> None:
        """Store or replace a secret value in process memory."""

        self._secrets[name] = value

    def get_secret(self, name: str) -> str | None:
        """Return a secret value for internal runtime use."""

        return self._secrets.get(name)

    def has_secret(self, name: str) -> bool:
        """Check whether a named secret exists without reading it."""

        return name in self._secrets

    def get_masked_secret(self, name: str) -> str | None:
        """Return a masked view of a secret for safe status responses.

        The masking logic is intentionally simple for the prototype. It shows
        only the final four characters when enough length is available.
        """

        value = self._secrets.get(name)
        if value is None:
            return None
        if len(value) <= 4:
            return "*" * len(value)
        return "*" * (len(value) - 4) + value[-4:]

    def clear_secret(self, name: str) -> None:
        """Delete one secret from memory if it exists."""

        self._secrets.pop(name, None)


def load_secret_from_environment(store: SecretStore, secret_name: str) -> bool:
    """Load a secret from a known environment variable if it is not already set.

    This backs the "load whatever key is already available" request: the backend
    process inherits the launching environment, so a key exported as e.g.
    `OPENAI_API_KEY` can be adopted into the in-memory store without the client
    ever sending the raw value. Returns whether the secret is present afterward.
    """

    if store.has_secret(secret_name):
        return True

    env_var = SECRET_ENVIRONMENT_VARIABLES.get(secret_name)
    if not env_var:
        return False

    value = os.environ.get(env_var)
    if value and value.strip():
        store.set_secret(secret_name, value.strip())
        return True
    return False
