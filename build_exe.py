"""Build standalone DDVirtualDrive.exe with PyInstaller (with bundled rclone.exe and icon)."""

from __future__ import annotations

import io
import os
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent
ASSETS = ROOT / "assets"
RCLONE_URL = "https://downloads.rclone.org/rclone-current-windows-amd64.zip"

sys.path.insert(0, str(ROOT))
from ddvirtualdrive.gui.theme import ensure_ico_file


def ensure_rclone_asset() -> Path:
    ASSETS.mkdir(parents=True, exist_ok=True)
    target = ASSETS / "rclone.exe"
    if target.exists() and target.stat().st_size > 10_000_000:
        print(f"Using cached rclone.exe ({target.stat().st_size // (1024*1024)} MB)")
        return target

    print("Downloading official rclone.exe to bundle inside EXE...")
    buf = io.BytesIO()
    with requests.get(
        RCLONE_URL,
        headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"},
        stream=True,
        timeout=120,
    ) as resp:
        resp.raise_for_status()
        for chunk in resp.iter_content(chunk_size=131072):
            if chunk:
                buf.write(chunk)
    buf.seek(0)
    with zipfile.ZipFile(buf) as zf:
        for member in zf.namelist():
            if os.path.basename(member).lower() == "rclone.exe":
                with zf.open(member) as src, open(target, "wb") as dst:
                    shutil.copyfileobj(src, dst)
                break
    if not target.exists():
        raise RuntimeError("Failed to extract rclone.exe")
    print(f"Downloaded rclone.exe ({target.stat().st_size // (1024*1024)} MB)")
    return target


def build() -> Path:
    ico = ensure_ico_file(ASSETS / "ddvirtualdrive.ico")
    rclone_exe = ensure_rclone_asset()

    cmd = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--clean",
        "--onefile",
        "--windowed",
        "--name", "DDVirtualDrive",
        f"--icon={ico}",
        f"--add-binary={rclone_exe};.",
        "--collect-all", "customtkinter",
        "--collect-all", "wsgidav",
        "--collect-all", "cheroot",
        "--hidden-import", "pystray._win32",
        "--hidden-import", "PIL._tkinter_finder",
        "--hidden-import", "websockets",
        str(ROOT / "main.py"),
    ]
    print("Running PyInstaller...")
    subprocess.run(cmd, cwd=str(ROOT), check=True)

    exe_path = ROOT / "dist" / "DDVirtualDrive.exe"
    if not exe_path.exists():
        raise RuntimeError("Build finished but dist/DDVirtualDrive.exe was not found.")

    downloads_dir = Path.home() / "Downloads"
    downloads_dir.mkdir(parents=True, exist_ok=True)
    dest_exe = downloads_dir / "DDVirtualDrive.exe"
    shutil.copy2(exe_path, dest_exe)
    print(f"Copied EXE to {dest_exe} ({dest_exe.stat().st_size / (1024*1024):.1f} MB)")
    return dest_exe


if __name__ == "__main__":
    build()
