"""Configuration manager with Windows DPAPI secret protection and multi-drive persistence."""

from __future__ import annotations

import base64
import ctypes
import ctypes.wintypes
import json
import os
import string
import sys
import threading
from pathlib import Path
from typing import Any


class _DATA_BLOB(ctypes.Structure):
    _fields_ = [
        ("cbData", ctypes.wintypes.DWORD),
        ("pbData", ctypes.POINTER(ctypes.c_char)),
    ]


def protect_secret(plaintext: str) -> str:
    """Encrypt a secret string using Windows DPAPI (per-user) and return base64."""
    if not plaintext:
        return ""
    if sys.platform != "win32":
        return "plain:" + base64.b64encode(plaintext.encode("utf-8")).decode("ascii")

    raw = plaintext.encode("utf-8")
    blob_in = _DATA_BLOB(len(raw), ctypes.create_string_buffer(raw, len(raw)))
    blob_out = _DATA_BLOB()
    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32
    ok = crypt32.CryptProtectData(
        ctypes.byref(blob_in),
        "DDVirtualDrive",
        None,
        None,
        None,
        0,
        ctypes.byref(blob_out),
    )
    if not ok:
        raise OSError("CryptProtectData failed")
    try:
        encrypted = ctypes.string_at(blob_out.pbData, blob_out.cbData)
        return "dpapi:" + base64.b64encode(encrypted).decode("ascii")
    finally:
        kernel32.LocalFree(blob_out.pbData)


def unprotect_secret(token: str) -> str:
    """Decrypt a DPAPI-protected secret string."""
    if not token:
        return ""
    if token.startswith("plain:"):
        return base64.b64decode(token[6:]).decode("utf-8")
    if token.startswith("dpapi:") and sys.platform == "win32":
        raw = base64.b64decode(token[6:])
        blob_in = _DATA_BLOB(len(raw), ctypes.create_string_buffer(raw, len(raw)))
        blob_out = _DATA_BLOB()
        crypt32 = ctypes.windll.crypt32
        kernel32 = ctypes.windll.kernel32
        ok = crypt32.CryptUnprotectData(
            ctypes.byref(blob_in),
            None,
            None,
            None,
            None,
            0,
            ctypes.byref(blob_out),
        )
        if not ok:
            return ""
        try:
            return ctypes.string_at(blob_out.pbData, blob_out.cbData).decode("utf-8")
        finally:
            kernel32.LocalFree(blob_out.pbData)
    return token


_DEFAULT_CONFIG: dict[str, Any] = {
    "drive_letter": "Z",
    "cache_dir": "",
    "cache_size_gb": 50,
    "chunk_size_mb": 64,
    "read_ahead_mb": 256,
    "buffer_size_mb": 128,
    "active_remote": "",
    "drives": {},
    "terabox_accounts": {},
    "auto_start": True,
    "minimize_to_tray": True,
    "auto_mount_on_start": True,
    "rclone_path": "",
    "preset": "balanced",
    "webdav_port": 0,
}


class Config:
    """Thread-safe configuration store backed by %APPDATA%/DDVirtualDrive/config.json."""

    _instance: Config | None = None
    _lock = threading.Lock()

    def __new__(cls) -> Config:
        with cls._lock:
            if cls._instance is None:
                cls._instance = super().__new__(cls)
                cls._instance._loaded = False
                cls._instance._rw_lock = threading.RLock()
            return cls._instance

    @staticmethod
    def appdata_dir() -> Path:
        base = Path(os.environ.get("APPDATA", Path.home())) / "DDVirtualDrive"
        base.mkdir(parents=True, exist_ok=True)
        return base

    @staticmethod
    def localappdata_dir() -> Path:
        base = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "DDVirtualDrive"
        base.mkdir(parents=True, exist_ok=True)
        return base

    @property
    def config_path(self) -> Path:
        return self.appdata_dir() / "config.json"

    def load(self) -> None:
        with self._rw_lock:
            self._data = dict(_DEFAULT_CONFIG)
            self._data["drives"] = {}
            self._data["terabox_accounts"] = {}
            self._data["cache_dir"] = str(self.localappdata_dir() / "cache")
            if self.config_path.exists():
                try:
                    with open(self.config_path, "r", encoding="utf-8") as f:
                        saved = json.load(f)
                    if isinstance(saved, dict):
                        self._data.update(saved)
                except (json.JSONDecodeError, OSError):
                    pass
            self._loaded = True

    def save(self) -> None:
        with self._rw_lock:
            self._ensure_loaded()
            self.config_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.config_path.with_suffix(".tmp")
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self._data, f, indent=2)
            os.replace(tmp, self.config_path)

    def _ensure_loaded(self) -> None:
        if not self._loaded:
            self.load()

    def get(self, key: str, default: Any = None) -> Any:
        with self._rw_lock:
            self._ensure_loaded()
            return self._data.get(key, default)

    def set(self, key: str, value: Any) -> None:
        with self._rw_lock:
            self._ensure_loaded()
            self._data[key] = value

    # ── Drive Profiles ─────────────────────────────────────────────────
    def get_drives(self) -> dict[str, dict[str, Any]]:
        with self._rw_lock:
            self._ensure_loaded()
            return dict(self._data.get("drives", {}))

    def set_drive(self, name: str, info: dict[str, Any]) -> None:
        with self._rw_lock:
            self._ensure_loaded()
            drives = self._data.setdefault("drives", {})
            drives[name] = info
            if not self._data.get("active_remote"):
                self._data["active_remote"] = name
            self.save()

    def remove_drive(self, name: str) -> None:
        with self._rw_lock:
            self._ensure_loaded()
            drives = self._data.setdefault("drives", {})
            drives.pop(name, None)
            accounts = self._data.setdefault("terabox_accounts", {})
            accounts.pop(name, None)
            if self._data.get("active_remote") == name:
                self._data["active_remote"] = next(iter(drives), "")
            self.save()

    # ── TeraBox Encrypted Credentials ──────────────────────────────────
    def save_terabox_account(
        self,
        name: str,
        ndus: str,
        domain: str = "https://www.terabox.com",
        cookie_header: str = "",
        email_or_user: str = "",
    ) -> None:
        with self._rw_lock:
            self._ensure_loaded()
            accounts = self._data.setdefault("terabox_accounts", {})
            accounts[name] = {
                "domain": domain,
                "user": email_or_user,
                "ndus_enc": protect_secret(ndus),
                "cookie_enc": protect_secret(cookie_header),
            }
            self.save()

    def get_terabox_account(self, name: str) -> dict[str, str] | None:
        with self._rw_lock:
            self._ensure_loaded()
            raw = self._data.get("terabox_accounts", {}).get(name)
            if not raw:
                return None
            return {
                "domain": raw.get("domain", "https://www.terabox.com"),
                "user": raw.get("user", ""),
                "ndus": unprotect_secret(raw.get("ndus_enc", "")),
                "cookie_header": unprotect_secret(raw.get("cookie_enc", "")),
            }

    # ── Paths & System Helpers ─────────────────────────────────────────
    def get_cache_dir(self) -> Path:
        with self._rw_lock:
            self._ensure_loaded()
            p = Path(self._data["cache_dir"])
            p.mkdir(parents=True, exist_ok=True)
            return p

    def get_rclone_path(self) -> str:
        with self._rw_lock:
            self._ensure_loaded()
            path = self._data.get("rclone_path", "")
            if path and os.path.isfile(path):
                return path
            # Check bundled inside PyInstaller temp dir or next to exe
            candidates = [
                self.appdata_dir() / "rclone" / "rclone.exe",
                Path(sys.executable).resolve().parent / "rclone.exe",
            ]
            meipass = getattr(sys, "_MEIPASS", None)
            if meipass:
                candidates.insert(0, Path(meipass) / "rclone.exe")
            for c in candidates:
                if c.exists():
                    return str(c)
            return ""

    @staticmethod
    def get_used_drive_letters() -> set[str]:
        if sys.platform != "win32":
            return set()
        bitmask = ctypes.windll.kernel32.GetLogicalDrives()
        return {
            string.ascii_uppercase[i]
            for i in range(26)
            if bitmask & (1 << i)
        }

    @classmethod
    def get_available_drive_letters(cls) -> list[str]:
        used = cls.get_used_drive_letters()
        return [c for c in string.ascii_uppercase[3:] if c not in used]
