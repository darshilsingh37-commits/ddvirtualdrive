"""Automated tests for DDVirtualDrive core, encryption, TeraBox API parsing, WebDAV, and rclone mount."""

from __future__ import annotations

import ctypes
import os
import posixpath
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from ddvirtualdrive.core.config import Config, protect_secret, unprotect_secret
from ddvirtualdrive.core.rclone_manager import RcloneManager
from ddvirtualdrive.core.startup import is_winfsp_installed
from ddvirtualdrive.core.terabox_auth import parse_cookie_input
from ddvirtualdrive.core.terabox_client import TeraBoxClient, TeraFile, normalize_path
from ddvirtualdrive.core.terabox_webdav import TeraBoxWebDAVServer


class InMemoryTeraBoxClient:
    """In-memory fake TeraBoxClient implementing the full client interface for tests."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        now = int(time.time())
        self.dirs: set[str] = {"/"}
        self.files: dict[str, TeraFile] = {
            "/readme.txt": TeraFile(101, "/readme.txt", "readme.txt", 14, False, now, now),
        }
        self.blobs: dict[str, bytes] = {
            "/readme.txt": b"DDVirtualDrive",
        }
        self._next_id = 200

    def get_quota(self) -> dict[str, int]:
        used = sum(len(b) for b in self.blobs.values())
        total = 1024 * 1024 * 1024 * 1024
        return {"total": total, "used": used, "free": total - used}

    def list_dir(self, dir_path: str = "/", use_cache: bool = True) -> dict[str, TeraFile]:
        norm = normalize_path(dir_path)
        with self._lock:
            out: dict[str, TeraFile] = {}
            for d in self.dirs:
                if d == "/":
                    continue
                if (posixpath.dirname(d) or "/") == norm:
                    name = posixpath.basename(d)
                    out[name] = TeraFile(0, d, name, 0, True, int(time.time()), int(time.time()))
            for fp, tf in self.files.items():
                if (posixpath.dirname(fp) or "/") == norm:
                    out[tf.name] = tf
            return out

    def stat(self, path: str) -> TeraFile | None:
        norm = normalize_path(path)
        with self._lock:
            if norm in self.dirs:
                return TeraFile(0, norm, posixpath.basename(norm), 0, True, int(time.time()), int(time.time()))
            return self.files.get(norm)

    def open_download_stream(self, tf: TeraFile, start: int = 0, end: int | None = None):
        with self._lock:
            blob = self.blobs[tf.path][start : None if end is None else end + 1]

        class _Resp:
            status_code = 206 if start > 0 else 200

            def iter_content(self, chunk_size: int = 65536):
                for i in range(0, len(blob), chunk_size):
                    yield blob[i : i + chunk_size]

            def close(self) -> None:
                pass

        return _Resp()

    def mkdir(self, remote_path: str) -> TeraFile:
        norm = normalize_path(remote_path)
        with self._lock:
            self.dirs.add(norm)
            return TeraFile(0, norm, posixpath.basename(norm), 0, True, int(time.time()), int(time.time()))

    def upload_file(self, local_path: str | os.PathLike[str], remote_path: str) -> TeraFile:
        norm = normalize_path(remote_path)
        with open(local_path, "rb") as f:
            data = f.read()
        with self._lock:
            self._next_id += 1
            tf = TeraFile(
                self._next_id,
                norm,
                posixpath.basename(norm),
                len(data),
                False,
                int(time.time()),
                int(time.time()),
            )
            self.files[norm] = tf
            self.blobs[norm] = data
            return tf

    def delete(self, remote_path: str) -> None:
        norm = normalize_path(remote_path)
        with self._lock:
            self.files.pop(norm, None)
            self.blobs.pop(norm, None)
            self.dirs.discard(norm)
            prefix = norm.rstrip("/") + "/"
            for k in [k for k in self.files if k.startswith(prefix)]:
                self.files.pop(k, None)
                self.blobs.pop(k, None)
            for d in [d for d in self.dirs if d.startswith(prefix)]:
                self.dirs.discard(d)

    def move(self, src_path: str, dest_path: str) -> None:
        src = normalize_path(src_path)
        dst = normalize_path(dest_path)
        with self._lock:
            if src in self.files:
                tf = self.files.pop(src)
                blob = self.blobs.pop(src)
                tf.path = dst
                tf.name = posixpath.basename(dst)
                self.files[dst] = tf
                self.blobs[dst] = blob
            elif src in self.dirs:
                self.dirs.discard(src)
                self.dirs.add(dst)
                sp = src.rstrip("/") + "/"
                dp = dst.rstrip("/") + "/"
                for k in [k for k in list(self.files) if k.startswith(sp)]:
                    nk = dp + k[len(sp) :]
                    tf = self.files.pop(k)
                    tf.path = nk
                    self.files[nk] = tf
                    self.blobs[nk] = self.blobs.pop(k)

    def copy(self, src_path: str, dest_path: str) -> None:
        src = normalize_path(src_path)
        dst = normalize_path(dest_path)
        with self._lock:
            if src in self.files:
                orig = self.files[src]
                self.files[dst] = TeraFile(
                    orig.fs_id + 1000,
                    dst,
                    posixpath.basename(dst),
                    orig.size,
                    False,
                    orig.mtime,
                    orig.ctime,
                )
                self.blobs[dst] = self.blobs[src]


class DDVirtualDriveTests(unittest.TestCase):
    def test_dpapi_roundtrip(self) -> None:
        secret = "ndus=test_token_123!@#"
        enc = protect_secret(secret)
        self.assertNotEqual(enc, secret)
        self.assertEqual(unprotect_secret(enc), secret)

    def test_cookie_parser(self) -> None:
        ndus1, hdr1 = parse_cookie_input("abc123token")
        self.assertEqual(ndus1, "abc123token")
        self.assertEqual(hdr1, "ndus=abc123token")

        ndus2, hdr2 = parse_cookie_input("Cookie: browserid=xyz; ndus=REAL_NDUS_VAL; lang=en")
        self.assertEqual(ndus2, "REAL_NDUS_VAL")
        self.assertIn("ndus=REAL_NDUS_VAL", hdr2)

    def test_terabox_token_extraction(self) -> None:
        c = TeraBoxClient("dummy")
        html = r'window.jsToken = decodeURIComponent("fn%28%22ABCD1234EFGH%22%29"); "bdstoken":"BDS998877","uk":123456'
        c._extract_tokens_from_html(html)
        self.assertEqual(c.js_token, "ABCD1234EFGH")
        self.assertEqual(c.bdstoken, "BDS998877")
        self.assertEqual(c.uk, "123456")
        self.assertEqual(normalize_path("\\Games\\My App\\"), "/Games/My App")

    def test_terabox_inplace_cache(self) -> None:
        c = TeraBoxClient("dummy")
        now = int(time.time())
        c._dir_cache["/docs"] = (
            float(now),
            {"a.txt": TeraFile(1, "/docs/a.txt", "a.txt", 10, False, now, now)},
        )
        c._cache_upsert(TeraFile(2, "/docs/b.txt", "b.txt", 20, False, now, now))
        self.assertIn("b.txt", c._dir_cache["/docs"][1])
        c._cache_remove("/docs/a.txt")
        self.assertNotIn("a.txt", c._dir_cache["/docs"][1])
        self.assertIn("b.txt", c._dir_cache["/docs"][1])

    def test_webdav_and_real_winfsp_rclone_mount(self) -> None:
        srv = TeraBoxWebDAVServer()
        fake = InMemoryTeraBoxClient()
        srv.provider.register_client("tbtest", fake)
        port = srv.start()
        try:
            base = f"http://127.0.0.1:{port}/tbtest"
            # HTTP WebDAV sanity checks
            r_get = requests.get(f"{base}/readme.txt", headers={"Range": "bytes=2-8"}, timeout=5)
            self.assertEqual(r_get.status_code, 206)
            self.assertEqual(r_get.content, b"Virtual")

            # Real rclone + WinFsp mount verification if WinFsp is present
            if not is_winfsp_installed():
                self.skipTest("WinFsp not installed on this machine")

            cfg = Config()
            rclone = RcloneManager(cfg)
            if not rclone.is_installed:
                # Check if build_exe already downloaded assets/rclone.exe
                asset_rclone = Path(__file__).resolve().parents[1] / "assets" / "rclone.exe"
                if asset_rclone.exists():
                    rclone_exe = asset_rclone
                else:
                    self.assertTrue(rclone.ensure_installed())
                    rclone_exe = rclone.exe_path
            else:
                rclone_exe = rclone.exe_path

            avail = Config.get_available_drive_letters()
            self.assertTrue(len(avail) > 0, "No free drive letters available for test")
            letter = avail[-1]

            tmp_dir = Path(tempfile.mkdtemp(prefix="ddvd_test_"))
            conf_file = tmp_dir / "rclone.conf"
            cache_dir = tmp_dir / "cache"
            conf_file.write_text(f"[tbtest]\ntype = webdav\nurl = {base}\nvendor = other\n", encoding="utf-8")

            proc = subprocess.Popen(
                [
                    str(rclone_exe),
                    f"--config={conf_file}",
                    "mount",
                    "tbtest:",
                    f"{letter}:",
                    "--vfs-cache-mode", "full",
                    "--vfs-write-back", "1s",
                    "--file-perms", "0777",
                    "--dir-perms", "0777",
                    "-o", "FileSecurity=D:P(A;;FA;;;WD)",
                    f"--cache-dir={cache_dir}",
                    "--volname", "DDVD_Test",
                    "--no-console",
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            try:
                mounted = False
                for _ in range(20):
                    time.sleep(0.5)
                    if os.path.isdir(f"{letter}:\\"):
                        mounted = True
                        break
                self.assertTrue(mounted, "Virtual drive letter did not appear")

                # Verify DRIVE_FIXED (type 3) so Windows app installers treat it as a local disk
                drive_type = ctypes.windll.kernel32.GetDriveTypeW(f"{letter}:\\")
                self.assertEqual(drive_type, 3, f"Expected DRIVE_FIXED (3), got {drive_type}")

                # Read, create folder, write file, copy, move, execute batch app, delete
                root = Path(f"{letter}:\\")
                self.assertEqual((root / "readme.txt").read_text(encoding="utf-8"), "DDVirtualDrive")

                app_dir = root / "TestApp"
                app_dir.mkdir()
                bat = app_dir / "hello.cmd"
                bat.write_text("@echo off\necho NATIVE_APP_OK\n", encoding="utf-8")
                res = subprocess.run(["cmd", "/c", str(bat)], capture_output=True, text=True, timeout=10)
                self.assertEqual(res.returncode, 0)
                self.assertIn("NATIVE_APP_OK", res.stdout)

                # Also verify native Win32 .exe execution directly from virtual drive
                exe_src = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "whoami.exe"
                if exe_src.exists():
                    exe_dst = app_dir / "native_whoami.exe"
                    shutil.copy2(exe_src, exe_dst)
                    exe_res = subprocess.run([str(exe_dst)], capture_output=True, text=True, timeout=10)
                    self.assertEqual(exe_res.returncode, 0)
                    self.assertTrue(len(exe_res.stdout.strip()) > 0)
                    exe_dst.unlink()

                copied = app_dir / "hello_copy.cmd"
                shutil.copy2(bat, copied)
                self.assertTrue(copied.exists())

                moved = app_dir / "hello_moved.cmd"
                shutil.move(str(copied), str(moved))
                self.assertTrue(moved.exists())
                self.assertFalse(copied.exists())

                # Wait briefly for VFS write-back to upload to fake TeraBox backend
                time.sleep(2.5)
                self.assertIn("/TestApp/hello.cmd", fake.files)
                self.assertIn("/TestApp/hello_moved.cmd", fake.files)

                moved.unlink()
                time.sleep(0.5)
                self.assertFalse(moved.exists())
            finally:
                proc.terminate()
                try:
                    proc.wait(timeout=8)
                except subprocess.TimeoutExpired:
                    proc.kill()
                shutil.rmtree(tmp_dir, ignore_errors=True)
        finally:
            srv.stop()


if __name__ == "__main__":
    unittest.main(verbosity=2)
