"""Multi-drive mount manager — mounts TeraBox & cloud drives as native local Windows disks."""

from __future__ import annotations

import logging
import os
import socket
import subprocess
import threading
import time
from dataclasses import dataclass
from typing import Callable

import requests

from ddvirtualdrive.core.config import Config
from ddvirtualdrive.core.rclone_manager import RcloneManager
from ddvirtualdrive.core.startup import is_winfsp_installed
from ddvirtualdrive.core.terabox_client import TeraBoxClient
from ddvirtualdrive.core.terabox_webdav import TeraBoxWebDAVServer

log = logging.getLogger(__name__)


class MountStatus:
    UNMOUNTED = "unmounted"
    MOUNTING = "mounting"
    MOUNTED = "mounted"
    ERROR = "error"


@dataclass
class ActiveMount:
    name: str
    drive_letter: str
    provider: str
    proc: subprocess.Popen
    rc_port: int
    log_path: str
    started_at: float


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class DriveMountManager:
    """Manages multiple simultaneous cloud mounts + embedded TeraBox WebDAV bridge."""

    def __init__(
        self,
        config: Config | None = None,
        rclone: RcloneManager | None = None,
    ) -> None:
        self.cfg = config or Config()
        self.rclone = rclone or RcloneManager(self.cfg)
        self.webdav = TeraBoxWebDAVServer()

        self._lock = threading.RLock()
        self._mounts: dict[str, ActiveMount] = {}
        self._statuses: dict[str, str] = {}
        self._errors: dict[str, str] = {}
        self._callbacks: list[Callable[[str, str], None]] = []
        self._stop_health = threading.Event()
        self._health_thread = threading.Thread(
            target=self._health_loop, daemon=True, name="ddvd-health"
        )
        self._health_thread.start()

    def on_status_change(self, cb: Callable[[str, str], None]) -> None:
        self._callbacks.append(cb)

    def _set_status(self, name: str, status: str, err: str = "") -> None:
        with self._lock:
            self._statuses[name] = status
            self._errors[name] = err
        for cb in self._callbacks:
            try:
                cb(name, status)
            except Exception:
                pass

    def get_status(self, name: str) -> str:
        with self._lock:
            m = self._mounts.get(name)
            if m and m.proc.poll() is None:
                return self._statuses.get(name, MountStatus.MOUNTED)
            return self._statuses.get(name, MountStatus.UNMOUNTED)

    def get_active_pids(self) -> list[int]:
        with self._lock:
            return [m.proc.pid for m in self._mounts.values() if m.proc.poll() is None]

    def get_error(self, name: str) -> str:
        with self._lock:
            return self._errors.get(name, "")

    def list_active_mounts(self) -> list[ActiveMount]:
        with self._lock:
            return list(self._mounts.values())

    def is_any_mounted(self) -> bool:
        with self._lock:
            return any(self.get_status(n) == MountStatus.MOUNTED for n in self._mounts)

    def _prepare_terabox_remote(self, name: str) -> tuple[bool, str]:
        acct = self.cfg.get_terabox_account(name)
        if not acct or not acct.get("ndus"):
            return False, "Missing TeraBox credentials. Please sign in again."

        client = TeraBoxClient(
            ndus=acct["ndus"],
            domain=acct.get("domain", "https://www.terabox.com"),
            cookie_header=acct.get("cookie_header", ""),
        )
        info = client.init_session()
        # Persist resolved domain if redirected
        if info.get("domain") and info["domain"] != acct.get("domain"):
            self.cfg.save_terabox_account(
                name,
                acct["ndus"],
                domain=info["domain"],
                cookie_header=acct.get("cookie_header", ""),
                email_or_user=acct.get("user", ""),
            )

        self.webdav.provider.register_client(name, client)
        dav_url = self.webdav.get_mount_url(name)
        ok, msg = self.rclone.upsert_remote(
            name,
            "webdav",
            {"url": dav_url, "vendor": "other"},
        )
        return ok, msg

    def mount_drive(self, name: str) -> tuple[bool, str]:
        """Mount a configured drive profile by name."""
        with self._lock:
            drives = self.cfg.get_drives()
            profile = drives.get(name)
            if not profile:
                return False, f"Drive profile '{name}' not found."

            letter = str(profile.get("drive_letter", "Z")).upper().rstrip(":")
            provider = str(profile.get("provider", "terabox"))
            volname = str(profile.get("volname") or f"DDVirtualDrive ({name})")

            if self.get_status(name) == MountStatus.MOUNTED:
                return True, f"Already mounted on {letter}:\\"

            if not is_winfsp_installed():
                msg = "WinFsp is not installed. Click 'Install WinFsp' in Settings."
                self._set_status(name, MountStatus.ERROR, msg)
                return False, msg

            if not self.rclone.ensure_installed():
                msg = "rclone engine could not be installed."
                self._set_status(name, MountStatus.ERROR, msg)
                return False, msg

            if os.path.isdir(f"{letter}:\\"):
                msg = f"Drive letter {letter}: is already in use by Windows."
                self._set_status(name, MountStatus.ERROR, msg)
                return False, msg

            self._set_status(name, MountStatus.MOUNTING)

        try:
            if provider == "terabox":
                ok, msg = self._prepare_terabox_remote(name)
                if not ok:
                    self._set_status(name, MountStatus.ERROR, msg)
                    return False, msg
        except Exception as exc:
            msg = str(exc)
            self._set_status(name, MountStatus.ERROR, msg)
            return False, msg

        cache_dir = str(self.cfg.get_cache_dir() / name)
        os.makedirs(cache_dir, exist_ok=True)
        log_dir = self.cfg.appdata_dir() / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        rclone_log = str(log_dir / f"rclone_{name}.log")
        try:
            if os.path.exists(rclone_log) and os.path.getsize(rclone_log) > 2 * 1024 * 1024:
                os.remove(rclone_log)
        except OSError:
            pass

        cache_gb = int(self.cfg.get("cache_size_gb", 50))
        chunk_mb = min(64, max(4, int(self.cfg.get("chunk_size_mb", 16))))
        ahead_mb = min(128, max(8, int(self.cfg.get("read_ahead_mb", 64))))
        buf_mb = min(16, max(4, int(self.cfg.get("buffer_size_mb", 8))))
        rc_port = _free_port()

        # Note: omitting --network-mode mounts as a Local Fixed Disk (DRIVE_FIXED),
        # which allows standard Windows installers and apps to install and run natively.
        cmd = [
            str(self.rclone.exe_path),
            f"--config={self.rclone.conf_path}",
            "mount",
            f"{name}:",
            f"{letter}:",
            "--vfs-cache-mode", "full",
            "--vfs-write-back", "3s",
            "--vfs-cache-poll-interval", "30s",
            "--vfs-cache-min-free-space", "2G",
            "--vfs-fast-fingerprint",
            "--no-checksum",
            "--vfs-handle-caching", "10s",
            "--vfs-links",
            "--vfs-read-chunk-streams", "4",
            f"--vfs-read-chunk-size={chunk_mb}M",
            "--vfs-read-chunk-size-limit", "256M",
            f"--vfs-cache-max-size={cache_gb}G",
            "--vfs-cache-max-age", "720h",
            f"--buffer-size={buf_mb}M",
            "--dir-cache-time", "10m",
            "--attr-timeout", "60s",
            f"--vfs-read-ahead={ahead_mb}M",
            "--transfers", "8",
            "--checkers", "8",
            f"--cache-dir={cache_dir}",
            "--volname", volname,
            "--file-perms", "0777",
            "--dir-perms", "0777",
            "-o", "FileSecurity=D:P(A;;FA;;;WD)",
            "--rc",
            "--rc-no-auth",
            f"--rc-addr=127.0.0.1:{rc_port}",
            "--no-check-certificate",
            "--no-console",
            f"--log-file={rclone_log}",
            "--log-level", "NOTICE",
        ]
        if provider in ("terabox", "webdav"):
            cmd.append("--no-modtime")

        log.info("Launching mount for %s on %s:", name, letter)
        try:
            # Never pipe stdout/stderr without draining; a full pipe buffer deadlocks WinFsp.
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except Exception as exc:
            self._set_status(name, MountStatus.ERROR, str(exc))
            return False, str(exc)

        for _ in range(25):
            time.sleep(0.6)
            if proc.poll() is not None:
                err_tail = self._read_log_tail(rclone_log)
                err = f"rclone exited: {err_tail[:260]}" if err_tail else "rclone exited unexpectedly."
                self._set_status(name, MountStatus.ERROR, err)
                return False, err
            if os.path.isdir(f"{letter}:\\"):
                with self._lock:
                    self._mounts[name] = ActiveMount(
                        name=name,
                        drive_letter=letter,
                        provider=provider,
                        proc=proc,
                        rc_port=rc_port,
                        log_path=rclone_log,
                        started_at=time.time(),
                    )
                self._set_status(name, MountStatus.MOUNTED)
                return True, f"Mounted {name} on {letter}:\\"

        try:
            proc.terminate()
        except Exception:
            pass
        err = "Mount timed out waiting for drive letter."
        self._set_status(name, MountStatus.ERROR, err)
        return False, err

    @staticmethod
    def _read_log_tail(log_path: str, max_chars: int = 240) -> str:
        try:
            with open(log_path, "r", encoding="utf-8", errors="ignore") as f:
                data = f.read()
            return data.strip()[-max_chars:]
        except OSError:
            return ""

    def unmount_drive(self, name: str) -> tuple[bool, str]:
        with self._lock:
            active = self._mounts.pop(name, None)
        if active is None:
            self._set_status(name, MountStatus.UNMOUNTED)
            return True, "Already unmounted."

        try:
            active.proc.terminate()
            try:
                active.proc.wait(timeout=8)
            except subprocess.TimeoutExpired:
                active.proc.kill()
                active.proc.wait(timeout=4)
        except Exception as exc:
            log.warning("Error stopping rclone for %s: %s", name, exc)

        if active.provider == "terabox":
            self.webdav.provider.unregister_client(name)

        self._set_status(name, MountStatus.UNMOUNTED)
        return True, f"Unmounted {name}."

    def mount_all_auto(self) -> list[tuple[str, bool, str]]:
        """Mount all drives configured with auto_mount=True."""
        results = []
        for name, profile in self.cfg.get_drives().items():
            if profile.get("auto_mount", True):
                ok, msg = self.mount_drive(name)
                results.append((name, ok, msg))
        return results

    def unmount_all(self) -> None:
        with self._lock:
            names = list(self._mounts.keys())
        for name in names:
            self.unmount_drive(name)
        self.webdav.stop()

    def refresh_vfs_cache(self, name: str) -> bool:
        with self._lock:
            m = self._mounts.get(name)
        if not m:
            return False
        try:
            r = requests.post(f"http://127.0.0.1:{m.rc_port}/vfs/forget", timeout=3)
            return r.status_code == 200
        except Exception:
            return False

    def get_rc_stats(self) -> dict[str, int]:
        """Aggregate live transfer stats from all mounted rclone RC endpoints."""
        total_bytes = 0
        speed_bps = 0
        transfers = 0
        with self._lock:
            mounts = list(self._mounts.values())

        for m in mounts:
            try:
                r = requests.post(f"http://127.0.0.1:{m.rc_port}/core/stats", timeout=1.5)
                if r.status_code == 200:
                    data = r.json()
                    total_bytes += int(data.get("bytes", 0))
                    speed_bps += int(data.get("speed", 0))
                    transfers += len(data.get("transferring") or [])
            except Exception:
                pass
        return {
            "total_bytes": total_bytes,
            "speed_bps": speed_bps,
            "active_transfers": transfers,
        }

    def _health_loop(self) -> None:
        while not self._stop_health.is_set():
            with self._lock:
                items = list(self._mounts.items())

            for name, m in items:
                if m.proc.poll() is not None:
                    err_tail = self._read_log_tail(m.log_path, 200)
                    with self._lock:
                        self._mounts.pop(name, None)
                    self._set_status(name, MountStatus.ERROR, f"Mount stopped: {err_tail}")
                elif not os.path.isdir(f"{m.drive_letter}:\\"):
                    self._set_status(name, MountStatus.ERROR, f"Drive {m.drive_letter}: disconnected")
                else:
                    if self._statuses.get(name) != MountStatus.MOUNTED:
                        self._set_status(name, MountStatus.MOUNTED)
            self._stop_health.wait(2.5)
