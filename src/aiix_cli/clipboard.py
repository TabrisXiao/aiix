"""Read the OS clipboard so the CLI input line can paste like a native field.

prompt_toolkit's default clipboard is in-memory only, so a Ctrl+V binding would
have nothing to paste. This reads the *real* system clipboard instead:

- Windows uses the Win32 clipboard APIs directly (no extra dependency, matching the
  renderer's existing `ctypes` use).
- Other platforms use `pyperclip` when it is installed.

Every path degrades to an empty string rather than raising, so a failed clipboard
read never breaks the prompt.
"""

from __future__ import annotations

import sys

# CF_UNICODETEXT — the Win32 clipboard format for null-terminated UTF-16 text.
_CF_UNICODETEXT = 13


def read_clipboard_text() -> str:
    """Return the OS clipboard's text, or an empty string when unavailable."""

    if sys.platform == "win32":
        text = _read_windows_clipboard()
        if text is not None:
            return text
    return _read_pyperclip() or ""


def _read_pyperclip() -> str | None:
    """Return clipboard text via `pyperclip`, or None when it is unusable."""

    try:
        import pyperclip

        return pyperclip.paste()
    except Exception:  # noqa: BLE001 - missing package or no backend: just no paste
        return None


def _read_windows_clipboard() -> str | None:
    """Return CF_UNICODETEXT from the Windows clipboard via the Win32 APIs.

    Returns an empty string when the clipboard holds no text, and None when the
    clipboard could not be opened (e.g. another process holds it) so the caller can
    fall back to another backend.
    """

    import ctypes
    from ctypes import wintypes

    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32

    user32.OpenClipboard.argtypes = [wintypes.HWND]
    user32.OpenClipboard.restype = wintypes.BOOL
    user32.GetClipboardData.argtypes = [wintypes.UINT]
    user32.GetClipboardData.restype = wintypes.HANDLE
    kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalLock.restype = wintypes.LPVOID
    kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalUnlock.restype = wintypes.BOOL

    try:
        if not user32.OpenClipboard(None):
            return None
        try:
            handle = user32.GetClipboardData(_CF_UNICODETEXT)
            if not handle:
                return ""
            pointer = kernel32.GlobalLock(handle)
            if not pointer:
                return ""
            try:
                return ctypes.wstring_at(pointer)
            finally:
                kernel32.GlobalUnlock(handle)
        finally:
            user32.CloseClipboard()
    except Exception:  # noqa: BLE001 - never let a clipboard read break the prompt
        return None
