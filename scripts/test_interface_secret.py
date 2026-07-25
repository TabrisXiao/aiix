"""Test persistent secret storage in the frontend gateway client.

Covers the two things the feature promises:

1. Auto-load: a key already in the (injected) vault seeds the orchestrator on
   session creation, without the user re-entering it.
2. Persist-on-set: `set_secret` writes the key to the vault and updates the
   in-session key, and an empty value clears it.

Also round-trips the real platform store (Windows Credential Manager / macOS
Keychain) when one is available, cleaning up the throwaway entry afterward.
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from aiix_interface import (  # noqa: E402
    InMemorySecretStore,
    InterfaceConfig,
    resolve_secret_store,
)
from inproc_harness import InProcApp  # noqa: E402


def _test_auto_load_and_persist() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        os.environ["AIIX_HOME"] = temp_dir

        store = InMemorySecretStore()
        # A key is already saved from a "previous run".
        store.set_secret("aiix", "openai_api_key", "sk-preexisting-key")

        config = InterfaceConfig.load()
        assert config.api_key is None, "no explicit key should be configured"
        app = InProcApp(config, secret_store=store)
        client = app.client
        app.start()
        try:
            # The stored key was adopted and seeded into the orchestrator's store
            # during the (blocking) session creation.
            secret_store = app.context.secret_store
            assert secret_store.has_secret(config.credential_name), (
                "stored key was not auto-loaded into the orchestrator"
            )
            print("auto-load stored key: ok")

            # Setting a new key persists it and updates the in-session key.
            set_status = client.set_secret("sk-brand-new-key")
            assert set_status.get("is_set") is True
            assert set_status.get("persisted") is True, "new key was not persisted to the vault"
            assert store.get_secret("aiix", "openai_api_key") == "sk-brand-new-key"
            assert config.api_key == "sk-brand-new-key"
            print("persist on set: ok")

            # An empty value clears the vault and the in-session key.
            clear_status = client.set_secret("")
            assert clear_status.get("is_set") is False
            assert store.get_secret("aiix", "openai_api_key") is None
            assert config.api_key is None
            print("clear secret: ok")
        finally:
            app.stop()


def _test_platform_store_round_trip() -> None:
    store = resolve_secret_store()
    print(f"platform store: {store.label} (persistent={store.is_persistent})")
    if not store.is_persistent:
        print("platform round-trip: skipped (no OS vault on this system)")
        return

    service, account = "aiix-selftest", "interface-secret-test"
    try:
        store.set_secret(service, account, "sk-round-trip-1")
        assert store.get_secret(service, account) == "sk-round-trip-1"
        store.set_secret(service, account, "sk-round-trip-2")
        assert store.get_secret(service, account) == "sk-round-trip-2"
    finally:
        store.delete_secret(service, account)
    assert store.get_secret(service, account) is None
    print("platform round-trip: ok")


def main() -> int:
    _test_auto_load_and_persist()
    _test_platform_store_round_trip()
    print("interface secret test passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
