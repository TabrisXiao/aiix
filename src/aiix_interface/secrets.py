"""Persistent, OS-native secret storage for the interface layer.

The backend keeps API keys only in process memory (`aiix.security.secret_store`).
That is deliberate — the backend never writes secrets to disk. But it means the
user would have to re-enter the key on every launch.

This module closes that gap on the *client* side. It stores the key once in the
operating system's own credential vault and loads it automatically on later runs:

- Windows -> Windows Credential Manager (via `advapi32` `Cred*` APIs)
- macOS   -> Keychain (via the `security` command-line tool)
- other   -> a non-persistent in-memory fallback (the user re-enters each run)

The value is handed to the backend at session creation, which moves it into its
in-memory store; the key on disk stays in the OS vault, encrypted per-user by the
OS. A new value entered by the user overwrites the stored one.
"""

from __future__ import annotations

import subprocess
import sys
from typing import Protocol


class SecretStoreError(RuntimeError):
    """Raised when a secret store operation fails."""


class SecretStore(Protocol):
    """Store, load, and delete one named secret in a per-user credential vault."""

    label: str
    is_persistent: bool

    def is_available(self) -> bool:
        """Return whether this store can be used on the current system."""

    def get_secret(self, service: str, account: str) -> str | None:
        """Return the stored secret for a service/account, or None when absent."""

    def set_secret(self, service: str, account: str, value: str) -> None:
        """Store (or overwrite) the secret for a service/account."""

    def delete_secret(self, service: str, account: str) -> None:
        """Remove the secret for a service/account; a missing entry is not an error."""


class InMemorySecretStore:
    """Non-persistent fallback used when no OS vault is available.

    It keeps values only for the lifetime of the process, so the user re-enters
    the key on the next launch. It is also handy for tests.
    """

    label = "in-memory (not persisted)"
    is_persistent = False

    def __init__(self) -> None:
        """Create an empty in-memory secret map."""

        self._values: dict[tuple[str, str], str] = {}

    def is_available(self) -> bool:
        """Report availability; the in-memory store always works."""

        return True

    def get_secret(self, service: str, account: str) -> str | None:
        """Return the in-memory value for a service/account, if present."""

        return self._values.get((service, account))

    def set_secret(self, service: str, account: str, value: str) -> None:
        """Store one value in memory."""

        self._values[(service, account)] = value

    def delete_secret(self, service: str, account: str) -> None:
        """Drop one value from memory if it exists."""

        self._values.pop((service, account), None)


class WindowsCredentialStore:
    """Store secrets in Windows Credential Manager via the `advapi32` Cred* APIs."""

    label = "Windows Credential Manager"
    is_persistent = True

    _CRED_TYPE_GENERIC = 1
    _CRED_PERSIST_LOCAL_MACHINE = 2
    _ERROR_NOT_FOUND = 1168

    def __init__(self) -> None:
        """Bind the Cred* functions and struct, tolerating non-Windows imports."""

        self._api = None
        if sys.platform != "win32":
            return
        try:
            self._api = _build_windows_credential_api()
        except Exception:  # noqa: BLE001
            self._api = None

    def is_available(self) -> bool:
        """Return whether the Credential Manager bindings loaded successfully."""

        return self._api is not None

    def _target(self, service: str, account: str) -> str:
        """Build the credential target name that keys one stored secret."""

        return f"{service}/{account}"

    def get_secret(self, service: str, account: str) -> str | None:
        """Read one generic credential blob and decode it as UTF-16-LE text."""

        if self._api is None:
            raise SecretStoreError("Windows Credential Manager is not available.")

        import ctypes  # local import keeps module import portable

        pointer = self._api.PCREDENTIAL()
        ok = self._api.CredRead(
            self._target(service, account),
            self._CRED_TYPE_GENERIC,
            0,
            ctypes.byref(pointer),
        )
        if not ok:
            error = ctypes.get_last_error()
            if error == self._ERROR_NOT_FOUND:
                return None
            raise SecretStoreError(f"CredRead failed with error {error}.")
        try:
            credential = pointer.contents
            size = int(credential.CredentialBlobSize)
            if size == 0:
                return ""
            blob = ctypes.string_at(credential.CredentialBlob, size)
            return blob.decode("utf-16-le", errors="ignore")
        finally:
            self._api.CredFree(pointer)

    def set_secret(self, service: str, account: str, value: str) -> None:
        """Write one generic credential blob encoded as UTF-16-LE."""

        if self._api is None:
            raise SecretStoreError("Windows Credential Manager is not available.")

        import ctypes

        blob = value.encode("utf-16-le")
        # Keep the buffer alive until CredWrite has copied it.
        blob_buffer = ctypes.create_string_buffer(blob, len(blob)) if blob else None

        credential = self._api.CREDENTIAL()
        credential.Flags = 0
        credential.Type = self._CRED_TYPE_GENERIC
        credential.TargetName = self._target(service, account)
        credential.CredentialBlobSize = len(blob)
        credential.CredentialBlob = (
            ctypes.cast(blob_buffer, ctypes.POINTER(ctypes.c_char)) if blob_buffer else None
        )
        credential.Persist = self._CRED_PERSIST_LOCAL_MACHINE
        credential.UserName = account

        ok = self._api.CredWrite(ctypes.byref(credential), 0)
        if not ok:
            raise SecretStoreError(f"CredWrite failed with error {ctypes.get_last_error()}.")

    def delete_secret(self, service: str, account: str) -> None:
        """Delete one generic credential, ignoring a missing entry."""

        if self._api is None:
            raise SecretStoreError("Windows Credential Manager is not available.")

        import ctypes

        ok = self._api.CredDelete(self._target(service, account), self._CRED_TYPE_GENERIC, 0)
        if not ok:
            error = ctypes.get_last_error()
            if error == self._ERROR_NOT_FOUND:
                return
            raise SecretStoreError(f"CredDelete failed with error {error}.")


class MacOSKeychainStore:
    """Store secrets in the macOS login Keychain via the `security` CLI."""

    label = "macOS Keychain"
    is_persistent = True

    def is_available(self) -> bool:
        """Return whether the `security` tool can be invoked."""

        if sys.platform != "darwin":
            return False
        try:
            subprocess.run(
                ["security", "help"],
                capture_output=True,
                check=False,
            )
            return True
        except (OSError, ValueError):
            return False

    def get_secret(self, service: str, account: str) -> str | None:
        """Return one generic password, or None when it is not found."""

        result = subprocess.run(
            ["security", "find-generic-password", "-s", service, "-a", account, "-w"],
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode != 0:
            return None
        return result.stdout.rstrip("\n")

    def set_secret(self, service: str, account: str, value: str) -> None:
        """Add or update one generic password (`-U` overwrites an existing entry)."""

        result = subprocess.run(
            [
                "security",
                "add-generic-password",
                "-U",
                "-s",
                service,
                "-a",
                account,
                "-w",
                value,
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode != 0:
            raise SecretStoreError(
                f"security add-generic-password failed: {result.stderr.strip()}"
            )

    def delete_secret(self, service: str, account: str) -> None:
        """Delete one generic password, ignoring a missing entry."""

        subprocess.run(
            ["security", "delete-generic-password", "-s", service, "-a", account],
            capture_output=True,
            text=True,
            check=False,
        )


def resolve_secret_store() -> SecretStore:
    """Return the best available secret store for the current platform.

    Falls back to a non-persistent in-memory store when no OS vault is usable, so
    the interface layer keeps working (the user just re-enters the key each run).
    """

    if sys.platform == "win32":
        windows_store = WindowsCredentialStore()
        if windows_store.is_available():
            return windows_store
    elif sys.platform == "darwin":
        keychain_store = MacOSKeychainStore()
        if keychain_store.is_available():
            return keychain_store
    return InMemorySecretStore()


def _build_windows_credential_api():
    """Build and return the ctypes bindings for the Windows Cred* APIs.

    Kept in a function so importing this module never touches Windows-only symbols
    on other platforms.
    """

    import ctypes
    import types
    from ctypes import wintypes

    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)

    class FILETIME(ctypes.Structure):
        _fields_ = [
            ("dwLowDateTime", wintypes.DWORD),
            ("dwHighDateTime", wintypes.DWORD),
        ]

    class CREDENTIAL(ctypes.Structure):
        _fields_ = [
            ("Flags", wintypes.DWORD),
            ("Type", wintypes.DWORD),
            ("TargetName", wintypes.LPWSTR),
            ("Comment", wintypes.LPWSTR),
            ("LastWritten", FILETIME),
            ("CredentialBlobSize", wintypes.DWORD),
            ("CredentialBlob", ctypes.POINTER(ctypes.c_char)),
            ("Persist", wintypes.DWORD),
            ("AttributeCount", wintypes.DWORD),
            ("Attributes", ctypes.c_void_p),
            ("TargetAlias", wintypes.LPWSTR),
            ("UserName", wintypes.LPWSTR),
        ]

    pcredential = ctypes.POINTER(CREDENTIAL)

    cred_read = advapi32.CredReadW
    cred_read.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(pcredential)]
    cred_read.restype = wintypes.BOOL

    cred_write = advapi32.CredWriteW
    cred_write.argtypes = [pcredential, wintypes.DWORD]
    cred_write.restype = wintypes.BOOL

    cred_delete = advapi32.CredDeleteW
    cred_delete.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD]
    cred_delete.restype = wintypes.BOOL

    cred_free = advapi32.CredFree
    cred_free.argtypes = [ctypes.c_void_p]
    cred_free.restype = None

    return types.SimpleNamespace(
        CREDENTIAL=CREDENTIAL,
        PCREDENTIAL=pcredential,
        CredRead=cred_read,
        CredWrite=cred_write,
        CredDelete=cred_delete,
        CredFree=cred_free,
    )
