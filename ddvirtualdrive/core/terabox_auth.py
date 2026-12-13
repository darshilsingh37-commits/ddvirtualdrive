"""TeraBox authentication helper — browser sign-in via Edge CDP or direct ndus cookie import."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import socket
import subprocess
import tempfile
import time
import urllib.parse
from pathlib import Path
from typing import Callable

import requests
import websockets

from ddvirtualdrive.core.terabox_client import TeraBoxClient

log = logging.getLogger(__name__)


def find_chromium_browser() -> str | None:
    """Locate Microsoft Edge or Google Chrome on Windows."""
    candidates = [
        os.path.join(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"), "Microsoft", "Edge", "Application", "msedge.exe"),
        os.path.join(os.environ.get("ProgramFiles", r"C:\Program Files"), "Microsoft", "Edge", "Application", "msedge.exe"),
        os.path.join(os.environ.get("ProgramFiles", r"C:\Program Files"), "Google", "Chrome", "Application", "chrome.exe"),
        os.path.join(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"), "Google", "Chrome", "Application", "chrome.exe"),
        os.path.join(os.environ.get("LocalAppData", ""), "Google", "Chrome", "Application", "chrome.exe"),
    ]
    for path in candidates:
        if path and os.path.isfile(path):
            return path
    return shutil.which("msedge") or shutil.which("chrome")


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


async def _cdp_get_cookies(ws_url: str) -> list[dict]:
    async with websockets.connect(ws_url, max_size=4 * 1024 * 1024) as ws:
        await ws.send(json.dumps({"id": 1, "method": "Network.getAllCookies"}))
        raw = await ws.recv()
        msg = json.loads(raw)
        return msg.get("result", {}).get("cookies", [])


def parse_cookie_input(raw_input: str) -> tuple[str, str]:
    """Extract (ndus, full_cookie_header) from raw ndus token or full Cookie string."""
    text = raw_input.strip()
    if text.lower().startswith("cookie:"):
        text = text.split(":", 1)[1].strip()
    if "=" not in text and ";" not in text:
        return text, f"ndus={text}"

    ndus = ""
    parts = []
    for seg in text.split(";"):
        if "=" in seg:
            k, v = seg.strip().split("=", 1)
            k = k.strip()
            v = v.strip()
            parts.append(f"{k}={v}")
            if k == "ndus":
                ndus = v
    return ndus, "; ".join(parts)


def verify_terabox_credentials(
    ndus: str,
    domain: str = "https://www.terabox.com",
    cookie_header: str = "",
) -> dict:
    """Validate TeraBox session and return account domain + quota info."""
    client = TeraBoxClient(ndus=ndus, domain=domain, cookie_header=cookie_header)
    return client.init_session()


def login_terabox_via_browser(
    status_cb: Callable[[str], None] | None = None,
    timeout_sec: int = 300,
) -> dict[str, str]:
    """Launch Edge/Chrome app window for user to sign into TeraBox, then capture session cookies."""
    browser = find_chromium_browser()
    if not browser:
        raise RuntimeError(
            "Microsoft Edge or Google Chrome not found. Please paste your TeraBox 'ndus' cookie manually."
        )

    port = _free_port()
    profile_dir = tempfile.mkdtemp(prefix="ddvd_tb_login_")
    cmd = [
        browser,
        f"--remote-debugging-port={port}",
        f"--user-data-dir={profile_dir}",
        "--no-first-run",
        "--no-default-browser-check",
        "--app=https://www.terabox.com/main",
    ]

    if status_cb:
        status_cb("Opening TeraBox login window… Sign in to your account.")

    proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    deadline = time.time() + timeout_sec
    found_ndus = ""
    found_domain = "https://www.terabox.com"
    found_cookie_header = ""

    try:
        while time.time() < deadline:
            if proc.poll() is not None:
                raise RuntimeError("Browser window was closed before login completed.")
            time.sleep(1.2)
            try:
                targets = requests.get(f"http://127.0.0.1:{port}/json/list", timeout=2).json()
            except Exception:
                continue

            ws_url = None
            for t in targets:
                if t.get("type") == "page" and t.get("webSocketDebuggerUrl"):
                    ws_url = t["webSocketDebuggerUrl"]
                    page_url = t.get("url", "")
                    if "terabox" in page_url or "1024tera" in page_url:
                        parsed = urllib.parse.urlparse(page_url)
                        if parsed.scheme and parsed.netloc:
                            found_domain = f"{parsed.scheme}://{parsed.netloc}"
                    break

            if not ws_url:
                continue

            try:
                cookies = asyncio.run(_cdp_get_cookies(ws_url))
            except Exception:
                continue

            tb_cookies = [
                c for c in cookies
                if any(d in c.get("domain", "") for d in ("terabox", "1024tera"))
            ]
            ndus_cookie = next((c for c in tb_cookies if c.get("name") == "ndus" and c.get("value")), None)
            if ndus_cookie:
                candidate_ndus = ndus_cookie["value"]
                candidate_hdr = "; ".join(f"{c['name']}={c['value']}" for c in tb_cookies)
                try:
                    info = verify_terabox_credentials(candidate_ndus, found_domain, candidate_hdr)
                    found_ndus = candidate_ndus
                    found_cookie_header = candidate_hdr
                    found_domain = info.get("domain", found_domain)
                    break
                except Exception:
                    # User may still be mid-login; continue polling
                    continue

        if not found_ndus:
            raise TimeoutError("Timed out waiting for TeraBox sign-in.")

        if status_cb:
            status_cb("TeraBox account verified ✓")
        return {
            "ndus": found_ndus,
            "domain": found_domain,
            "cookie_header": found_cookie_header,
            "total_bytes": str(info["quota"]["total"]),
            "used_bytes": str(info["quota"]["used"]),
        }
    finally:
        try:
            proc.terminate()
            proc.wait(timeout=3)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
        shutil.rmtree(profile_dir, ignore_errors=True)
