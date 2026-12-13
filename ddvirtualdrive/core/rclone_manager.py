"""Rclone lifecycle & multi-cloud remote manager."""

from __future__ import annotations

import io
import json
import logging
import os
import shutil
import subprocess
import zipfile
from pathlib import Path
from typing import Any, Callable

from ddvirtualdrive.core.config import Config

log = logging.getLogger(__name__)

RCLONE_DOWNLOAD_URL = "https://downloads.rclone.org/rclone-current-windows-amd64.zip"

# provider_key -> (display_name, rclone_type, badge)
PROVIDERS: dict[str, tuple[str, str, str]] = {
    "terabox":  ("TeraBox",            "webdav",   "TB"),
    "gdrive":   ("Google Drive",       "drive",    "GD"),
    "onedrive": ("OneDrive",           "onedrive", "OD"),
    "dropbox":  ("Dropbox",            "dropbox",  "DB"),
    "mega":     ("MEGA",               "mega",     "MG"),
    "webdav":   ("WebDAV / Nextcloud", "webdav",   "WD"),
    "s3":       ("Amazon S3 / R2",     "s3",       "S3"),
    "b2":       ("Backblaze B2",       "b2",       "B2"),
}


class RcloneManager:
    """Downloads, configures, and queries rclone for all supported cloud providers."""

    def __init__(self, config: Config | None = None) -> None:
        self.cfg = config or Config()

    @property
    def install_dir(self) -> Path:
        return self.cfg.appdata_dir() / "rclone"

    @property
    def exe_path(self) -> Path:
        custom = self.cfg.get_rclone_path()
        if custom:
            return Path(custom)
        return self.install_dir / "rclone.exe"

    @property
    def conf_path(self) -> Path:
        return self.cfg.appdata_dir() / "rclone.conf"

    @property
    def is_installed(self) -> bool:
        return self.exe_path.exists()

    def ensure_installed(
        self,
        progress_cb: Callable[[str], None] | None = None,
    ) -> bool:
        """Ensure rclone.exe is available (uses bundled copy or downloads official binary)."""
        if self.is_installed:
            return True

        try:
            if progress_cb:
                progress_cb("Downloading rclone engine…")
            import requests

            urls = [RCLONE_DOWNLOAD_URL]
            try:
                rel = requests.get(
                    "https://api.github.com/repos/rclone/rclone/releases/latest",
                    headers={"User-Agent": "DDVirtualDrive/1.0"},
                    timeout=15,
                ).json()
                for a in rel.get("assets", []):
                    if "windows-amd64.zip" in a.get("name", ""):
                        urls.append(a["browser_download_url"])
                        break
            except Exception:
                pass

            data = io.BytesIO()
            downloaded = False
            last_err: Exception | None = None
            for url in urls:
                try:
                    data = io.BytesIO()
                    with requests.get(
                        url,
                        headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"},
                        stream=True,
                        timeout=120,
                    ) as resp:
                        resp.raise_for_status()
                        for chunk in resp.iter_content(chunk_size=131072):
                            if chunk:
                                data.write(chunk)
                    downloaded = True
                    break
                except Exception as exc:
                    last_err = exc
            if not downloaded:
                raise RuntimeError(f"Download failed: {last_err}")
            data.seek(0)

            if progress_cb:
                progress_cb("Extracting rclone engine…")
            self.install_dir.mkdir(parents=True, exist_ok=True)
            with zipfile.ZipFile(data) as zf:
                for member in zf.namelist():
                    basename = os.path.basename(member)
                    if basename.lower() == "rclone.exe":
                        dest = self.install_dir / "rclone.exe"
                        with zf.open(member) as src, open(dest, "wb") as dst:
                            shutil.copyfileobj(src, dst)
                        break

            if not (self.install_dir / "rclone.exe").exists():
                raise RuntimeError("rclone.exe not found inside downloaded archive")

            self.cfg.set("rclone_path", str(self.install_dir / "rclone.exe"))
            self.cfg.save()
            if progress_cb:
                progress_cb("rclone installed ✓")
            return True
        except Exception as exc:
            log.exception("Failed to install rclone")
            if progress_cb:
                progress_cb(f"rclone install failed: {exc}")
            return False

    def _run(self, args: list[str], timeout: int = 30) -> subprocess.CompletedProcess[str]:
        cmd = [str(self.exe_path), f"--config={self.conf_path}"] + args
        return subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )

    def get_version(self) -> str:
        if not self.is_installed:
            return "not installed"
        try:
            r = self._run(["version", "--check=false"], timeout=10)
            return r.stdout.strip().splitlines()[0].replace("rclone ", "")
        except Exception:
            return "unknown"

    def list_remotes(self) -> list[str]:
        if not self.is_installed:
            return []
        try:
            r = self._run(["listremotes"], timeout=10)
            return [n.strip().rstrip(":") for n in r.stdout.splitlines() if n.strip()]
        except Exception:
            return []

    def upsert_remote(
        self,
        name: str,
        rclone_type: str,
        params: dict[str, str] | None = None,
        timeout: int = 180,
    ) -> tuple[bool, str]:
        """Create or update an rclone remote cleanly."""
        if not self.ensure_installed():
            return False, "Could not install rclone."

        existing = self.list_remotes()
        action = "update" if name in existing else "create"
        if action == "update":
            # Delete & recreate when type changes or clean params needed
            cmd = ["config", "update", name]
        else:
            cmd = ["config", "create", name, rclone_type]

        for k, v in (params or {}).items():
            if v != "":
                cmd.append(f"{k}={v}")

        try:
            r = self._run(cmd, timeout=timeout)
            if r.returncode == 0:
                return True, f"Remote '{name}' configured."
            return False, (r.stderr or r.stdout).strip()[:300]
        except subprocess.TimeoutExpired:
            return False, "Authorization timed out."
        except Exception as exc:
            return False, str(exc)

    def add_oauth_remote(
        self,
        name: str,
        provider_key: str,
        extra_params: dict[str, str] | None = None,
    ) -> tuple[bool, str]:
        """Create an OAuth remote (Google Drive, OneDrive, Dropbox) via browser flow."""
        if provider_key not in PROVIDERS:
            return False, f"Unknown provider: {provider_key}"
        if not self.ensure_installed():
            return False, "Could not install rclone."

        _, rclone_type, _ = PROVIDERS[provider_key]
        if name in self.list_remotes():
            self.remove_remote(name)

        # rclone config create <name> <type> launches local OAuth web flow automatically
        cmd = ["config", "create", name, rclone_type]
        if provider_key == "gdrive":
            cmd.append("scope=drive")
        for k, v in (extra_params or {}).items():
            if v:
                cmd.append(f"{k}={v}")
        try:
            r = self._run(cmd, timeout=180)
            if r.returncode == 0:
                return True, f"{PROVIDERS[provider_key][0]} connected!"
            return False, (r.stderr or r.stdout).strip()[:300]
        except subprocess.TimeoutExpired:
            return False, "Browser OAuth timed out (3 minutes)."
        except Exception as exc:
            return False, str(exc)

    def remove_remote(self, name: str) -> tuple[bool, str]:
        if not self.is_installed:
            return True, "Removed."
        try:
            r = self._run(["config", "delete", name], timeout=15)
            return r.returncode == 0, (r.stderr or "Removed.").strip()
        except Exception as exc:
            return False, str(exc)

    def test_remote(self, name: str) -> tuple[bool, str]:
        try:
            r = self._run(["lsd", f"{name}:"], timeout=25)
            if r.returncode == 0:
                return True, "Connection OK ✓"
            return False, (r.stderr or r.stdout).strip()[:200]
        except subprocess.TimeoutExpired:
            return False, "Connection timed out."
        except Exception as exc:
            return False, str(exc)

    def get_remote_info(self, name: str) -> dict[str, Any]:
        try:
            r = self._run(["about", f"{name}:", "--json"], timeout=20)
            if r.returncode == 0:
                return json.loads(r.stdout)
        except Exception:
            pass
        return {}
