"""Local secret storage (API keys). Windows: DPAPI (bound to the current Windows user).
Other OS: base64 in a file readable only by the owner."""
from __future__ import annotations

import base64
import json
import os
import re
import threading
from pathlib import Path

from .paths import config_dir

FILE_NAME = "secrets.json"
_ENTROPY = b"TakeCut.secret_store.v1"
_NAME_RE = re.compile(r"^[A-Za-z0-9_.\-]{1,100}$")
_lock = threading.RLock()

if os.name == "nt":
    import ctypes
    from ctypes import wintypes

    class _DataBlob(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

    _crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _CRYPTPROTECT_UI_FORBIDDEN = 0x1
    _crypt32.CryptProtectData.argtypes = [
        ctypes.POINTER(_DataBlob), wintypes.LPCWSTR, ctypes.POINTER(_DataBlob), ctypes.c_void_p,
        ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(_DataBlob),
    ]
    _crypt32.CryptProtectData.restype = wintypes.BOOL
    _crypt32.CryptUnprotectData.argtypes = [
        ctypes.POINTER(_DataBlob), ctypes.c_void_p, ctypes.POINTER(_DataBlob), ctypes.c_void_p,
        ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(_DataBlob),
    ]
    _crypt32.CryptUnprotectData.restype = wintypes.BOOL
    _kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    _kernel32.LocalFree.restype = ctypes.c_void_p

    def _blob(data: bytes):
        buf = ctypes.create_string_buffer(data, len(data))
        return _DataBlob(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char))), buf

    def _protect(data: bytes) -> bytes:
        inp, _b1 = _blob(data)
        ent, _b2 = _blob(_ENTROPY)
        out = _DataBlob()
        ok = _crypt32.CryptProtectData(ctypes.byref(inp), "TakeCut", ctypes.byref(ent), None, None,
                                       _CRYPTPROTECT_UI_FORBIDDEN, ctypes.byref(out))
        if not ok:
            raise OSError(ctypes.get_last_error(), "CryptProtectData falhou")
        try:
            return ctypes.string_at(out.pbData, out.cbData)
        finally:
            _kernel32.LocalFree(ctypes.cast(out.pbData, ctypes.c_void_p))

    def _unprotect(data: bytes) -> bytes:
        inp, _b1 = _blob(data)
        ent, _b2 = _blob(_ENTROPY)
        out = _DataBlob()
        ok = _crypt32.CryptUnprotectData(ctypes.byref(inp), None, ctypes.byref(ent), None, None,
                                         _CRYPTPROTECT_UI_FORBIDDEN, ctypes.byref(out))
        if not ok:
            raise OSError(ctypes.get_last_error(), "CryptUnprotectData falhou")
        try:
            return ctypes.string_at(out.pbData, out.cbData)
        finally:
            _kernel32.LocalFree(ctypes.cast(out.pbData, ctypes.c_void_p))

    SCHEME = "dpapi"
else:
    def _protect(data: bytes) -> bytes:
        return data

    def _unprotect(data: bytes) -> bytes:
        return data

    SCHEME = "b64"


def _path() -> Path:
    return config_dir() / FILE_NAME


def _check_name(name: str) -> str:
    if not isinstance(name, str) or not _NAME_RE.match(name):
        raise ValueError("nome de segredo inválido")
    return name


def _load() -> dict:
    p = _path()
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(raw, dict) or raw.get("scheme") != SCHEME or not isinstance(raw.get("secrets"), dict):
        return {}
    return {k: v for k, v in raw["secrets"].items() if isinstance(k, str) and isinstance(v, str)}


def _save(entries: dict) -> None:
    p = _path()
    tmp = p.with_name(p.name + ".tmp")
    payload = json.dumps({"version": 1, "scheme": SCHEME, "secrets": entries}, indent=2)
    tmp.write_text(payload, encoding="utf-8")
    if os.name != "nt":
        os.chmod(tmp, 0o600)
    os.replace(tmp, p)
    if os.name != "nt":
        os.chmod(p, 0o600)


def set_secret(name: str, value: str) -> None:
    _check_name(name)
    if value is None or value == "":
        delete_secret(name)
        return
    if not isinstance(value, str):
        raise ValueError("o segredo deve ser texto")
    enc = base64.b64encode(_protect(value.encode("utf-8"))).decode("ascii")
    with _lock:
        entries = _load()
        entries[name] = enc
        _save(entries)


def get_secret(name: str) -> str | None:
    _check_name(name)
    with _lock:
        enc = _load().get(name)
    if not enc:
        return None
    try:
        return _unprotect(base64.b64decode(enc.encode("ascii"), validate=True)).decode("utf-8")
    except (OSError, ValueError, UnicodeDecodeError):
        return None


def delete_secret(name: str) -> None:
    _check_name(name)
    with _lock:
        entries = _load()
        if name in entries:
            del entries[name]
            _save(entries)


def masked(name: str) -> str | None:
    value = get_secret(name)
    if not value:
        return None
    return "••••" + (value[-4:] if len(value) >= 8 else "")
