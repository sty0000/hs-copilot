from __future__ import annotations

import base64
import ctypes
import sys
from ctypes import wintypes


class SecretEncryptionError(RuntimeError):
    """Raised when a provided secret cannot be safely persisted."""


class _DataBlob(ctypes.Structure):
    _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_byte))]


def _to_blob(data: bytes) -> tuple[_DataBlob, ctypes.Array[ctypes.c_char]]:
    buffer = ctypes.create_string_buffer(data)
    return _DataBlob(len(data), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_byte))), buffer


def _crypt_protect_data(data: bytes) -> bytes:
    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    crypt_protect = crypt32.CryptProtectData
    crypt_protect.argtypes = [
        ctypes.POINTER(_DataBlob), wintypes.LPCWSTR, ctypes.POINTER(_DataBlob),
        ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(_DataBlob),
    ]
    crypt_protect.restype = wintypes.BOOL
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p

    source, source_buffer = _to_blob(data)
    output = _DataBlob()
    if not crypt_protect(ctypes.byref(source), None, None, None, None, 0, ctypes.byref(output)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return ctypes.string_at(output.pbData, output.cbData)
    finally:
        if output.pbData:
            kernel32.LocalFree(ctypes.cast(output.pbData, ctypes.c_void_p))
        del source_buffer


def _crypt_unprotect_data(data: bytes) -> bytes:
    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    crypt_unprotect = crypt32.CryptUnprotectData
    crypt_unprotect.argtypes = [
        ctypes.POINTER(_DataBlob), ctypes.POINTER(wintypes.LPWSTR), ctypes.POINTER(_DataBlob),
        ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(_DataBlob),
    ]
    crypt_unprotect.restype = wintypes.BOOL
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p

    source, source_buffer = _to_blob(data)
    output = _DataBlob()
    if not crypt_unprotect(ctypes.byref(source), None, None, None, None, 0, ctypes.byref(output)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return ctypes.string_at(output.pbData, output.cbData)
    finally:
        if output.pbData:
            kernel32.LocalFree(ctypes.cast(output.pbData, ctypes.c_void_p))
        del source_buffer


def encrypt_secret(value: str | None) -> str | None:
    """Encrypt a non-empty secret for the current Windows user when available."""
    if not value or sys.platform != "win32":
        return value
    try:
        protected = _crypt_protect_data(value.encode("utf-8"))
    except (OSError, AttributeError) as exc:
        raise SecretEncryptionError("无法使用 Windows DPAPI 加密 API key") from exc
    return "dpapi:" + base64.b64encode(protected).decode("ascii")


def decrypt_secret(value: str | None) -> str | None:
    """Decrypt DPAPI values without exposing unavailable ciphertext as a key."""
    if not value or not value.startswith("dpapi:"):
        return value
    if sys.platform != "win32":
        return None
    try:
        protected = base64.b64decode(value[6:], validate=True)
        return _crypt_unprotect_data(protected).decode("utf-8")
    except (OSError, AttributeError, UnicodeDecodeError, ValueError):
        return None
