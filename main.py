#!/usr/bin/env python3
"""DDVirtualDrive entry point with single-instance guard and Windows startup flags."""

from __future__ import annotations

import argparse
import ctypes
import logging
import os
import socket
import sys
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from ddvirtualdrive.core.config import Config
from ddvirtualdrive.gui.app import DDVirtualDriveApp


def _setup_logging() -> None:
    log_dir = Config.appdata_dir() / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        handlers=[
            logging.FileHandler(log_dir / "ddvirtualdrive.log", encoding="utf-8"),
        ],
    )


def _notify_existing_instance() -> bool:
    """If another instance is already running, send SHOW and return True."""
    port_file = Config.appdata_dir() / "ipc.port"
    if not port_file.exists():
        return False
    try:
        port = int(port_file.read_text(encoding="utf-8").strip())
        with socket.create_connection(("127.0.0.1", port), timeout=1.5) as s:
            s.sendall(b"SHOW\n")
        return True
    except Exception:
        return False


def main() -> None:
    parser = argparse.ArgumentParser(description="DDVirtualDrive")
    parser.add_argument("--minimized", action="store_true", help="Start minimized to system tray")
    parser.add_argument("--automount", action="store_true", help="Auto-mount configured drives")
    args, _ = parser.parse_known_args()

    _setup_logging()

    mutex_handle = None
    if sys.platform == "win32":
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        mutex_handle = kernel32.CreateMutexW(None, False, "Local\\DDVirtualDrive_Instance_Mutex")
        if ctypes.get_last_error() == 183:  # ERROR_ALREADY_EXISTS
            if _notify_existing_instance():
                return

    try:
        app = DDVirtualDriveApp(minimized=args.minimized, automount=args.automount)
        app.mainloop()
    finally:
        if mutex_handle and sys.platform == "win32":
            kernel32.CloseHandle(mutex_handle)


if __name__ == "__main__":
    main()
