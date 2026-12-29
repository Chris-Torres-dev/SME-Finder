"""Current-user Windows Data Protection API for packaged workspace keys."""
from __future__ import annotations

import base64
import ctypes
import sys
from ctypes import wintypes

PREFIX = "dpapi-user-v1:"
_UI_FORBIDDEN = 0x1


class VaultError(RuntimeError):
    """A safe message for the UI, without any provider key material."""


class _Blob(ctypes.Structure):
    _fields_ = [("size", wintypes.DWORD), ("data", ctypes.c_void_p)]


def _transform(data: bytes, *, protect: bool) -> bytes:
    if sys.platform != "win32" or not data:
        raise VaultError("Windows account protection is unavailable.")
    crypt = ctypes.WinDLL("crypt32.dll", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32.dll", use_last_error=True)
    transform = crypt.CryptProtectData if protect else crypt.CryptUnprotectData
    # Description, extra entropy, reserved and prompt parameters are all NULL.
    transform.argtypes = [
        ctypes.POINTER(_Blob), ctypes.c_void_p, ctypes.POINTER(_Blob),
        ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(_Blob),
    ]
    transform.restype = wintypes.BOOL
    kernel.LocalFree.argtypes = [ctypes.c_void_p]
    kernel.LocalFree.restype = ctypes.c_void_p
    source = ctypes.create_string_buffer(data)
    incoming = _Blob(len(data), ctypes.addressof(source))
    outgoing = _Blob()
    try:
        # No CRYPTPROTECT_LOCAL_MACHINE flag. Keys must belong to this user.
        if not transform(ctypes.byref(incoming), None, None, None, None,
                         _UI_FORBIDDEN, ctypes.byref(outgoing)):
            raise VaultError("Windows could not access the local key. Reconnect Gemini in Usage.")
        return ctypes.string_at(outgoing.data, outgoing.size)
    finally:
        ctypes.memset(incoming.data, 0, incoming.size)
        if outgoing.data:
            ctypes.memset(outgoing.data, 0, outgoing.size)
            kernel.LocalFree(outgoing.data)


def protect_key(key: str) -> str:
    protected = _transform(key.encode("utf-8"), protect=True)
    return PREFIX + base64.b64encode(protected).decode("ascii")


def read_key(stored: str) -> str:
    if not stored.startswith(PREFIX):
        raise VaultError("Reconnect Gemini in Usage to save the key for this Windows account.")
    try:
        protected = base64.b64decode(stored[len(PREFIX):], validate=True)
        return _transform(protected, protect=False).decode("utf-8")
    except ValueError:
        raise VaultError("The saved key is unreadable. Reconnect Gemini in Usage.") from None
