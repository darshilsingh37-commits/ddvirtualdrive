"""Windows startup persistence, single-instance lock, and WinFsp environment checks."""

from __future__ import annotations

import logging
import os
import subprocess
import sys
from pathlib import Path

log = logging.getLogger(__name__)

APP_REG_NAME = "DDVirtualDrive"
RUN_KEY_PATH = r"Software\Microsoft\Windows\CurrentVersion\Run"


def get_launch_command(minimized: bool = True, automount: bool = True) -> str:
    """Build the command string registered for Windows login startup."""
    flags = []
    if minimized:
        flags.append("--minimized")
    if automount:
        flags.append("--automount")
    flag_str = (" " + " ".join(flags)) if flags else ""

    if getattr(sys, "frozen", False):
        exe = str(Path(sys.executable).resolve())
        return f'"{exe}"{flag_str}'

    # Script mode: prefer pythonw.exe so no console window flashes on boot
    py = Path(sys.executable).resolve()
    pyw = py.with_name("pythonw.exe")
    runner = str(pyw if pyw.exists() else py)
    main_py = str(Path(__file__).resolve().parents[2] / "main.py")
    return f'"{runner}" "{main_py}"{flag_str}'


def is_startup_enabled() -> bool:
    """Return True if DDVirtualDrive is registered to run on Windows startup."""
    if sys.platform != "win32":
        return False
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY_PATH, 0, winreg.KEY_READ) as key:
            val, _ = winreg.QueryValueEx(key, APP_REG_NAME)
            return bool(val)
    except OSError:
        return False


def set_startup_enabled(enabled: bool) -> tuple[bool, str]:
    """Enable or disable automatic startup on Windows user logon (no admin needed)."""
    if sys.platform != "win32":
        return False, "Windows only."
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY_PATH, 0, winreg.KEY_SET_VALUE) as key:
            if enabled:
                cmd = get_launch_command(minimized=True, automount=True)
                winreg.SetValueEx(key, APP_REG_NAME, 0, winreg.REG_SZ, cmd)
                log.info("Registered Windows startup: %s", cmd)
                return True, "Startup persistence enabled (mounts automatically after reboot)."
            else:
                try:
                    winreg.DeleteValue(key, APP_REG_NAME)
                except FileNotFoundError:
                    pass
                return True, "Startup persistence disabled."
    except OSError as exc:
        log.exception("Failed to update startup registry")
        return False, f"Failed to update Windows startup: {exc}"


def is_winfsp_installed() -> bool:
    """Check whether WinFsp driver DLL is installed on this Windows system."""
    if sys.platform != "win32":
        return False
    candidates = [
        Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / "WinFsp" / "bin" / "winfsp-x64.dll",
        Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "WinFsp" / "bin" / "winfsp-x64.dll",
    ]
    return any(p.exists() for p in candidates)


def install_winfsp_via_winget() -> tuple[bool, str]:
    """Attempt silent/interactive WinFsp installation via winget."""
    try:
        proc = subprocess.run(
            ["winget", "install", "--id", "WinFsp.WinFsp", "-e", "--accept-source-agreements", "--accept-package-agreements"],
            capture_output=True,
            text=True,
            timeout=180,
        )
        if proc.returncode == 0 or is_winfsp_installed():
            return True, "WinFsp installed successfully."
        return False, (proc.stderr or proc.stdout or "winget install failed").strip()[:250]
    except Exception as exc:
        return False, str(exc)


def open_in_explorer(drive_letter: str) -> None:
    """Open the mounted drive letter in Windows File Explorer."""
    target = f"{drive_letter.rstrip(':')}:\\"
    if sys.platform == "win32" and os.path.isdir(target):
        os.startfile(target)  # type: ignore[attr-defined]
