"""TeraBox authentication helper — browser sign-in via Edge CDP or direct ndus cookie import."""

from __future__ import annotations

import json
import logging
import os
import shutil
import socket
import subprocess
import tempfile
import time
import urllib.parse
from typing import Callable

import requests
from websockets.sync.client import connect as ws_connect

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


def _cdp_get_browser_cookies(ws_url: str) -> list[dict]:
    with ws_connect(ws_url, max_size=8 * 1024 * 1024, open_timeout=5) as ws:
        ws.send(json.dumps({"id": 1, "method": "Storage.getCookies"}))
        while True:
            raw = ws.recv(timeout=5)
            msg = json.loads(raw)
            if msg.get("id") == 1:
                return msg.get("result", {}).get("cookies", [])


def _cdp_close_browser(ws_url: str) -> None:
    if not ws_url:
        return
    try:
        with ws_connect(ws_url, open_timeout=2) as ws:
            ws.send(json.dumps({"id": 1, "method": "Browser.close"}))
    except Exception:
        pass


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
    timeout_sec: int = 600,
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
        "--remote-allow-origins=*",
        f"--user-data-dir={profile_dir}",
        "--no-first-run",
        "--no-default-browser-check",
        "--app=https://www.terabox.com/main",
    ]
    if "msedge" in os.path.basename(browser).lower():
        cmd.append("--edge-skip-compat-layer-relaunch")

    if status_cb:
        status_cb("Opening TeraBox login window… Sign in to your account.")
    log.info("Launching TeraBox auth browser: %s on CDP port %d", browser, port)

    proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    start_ts = time.time()
    deadline = start_ts + timeout_sec
    found_ndus = ""
    found_domain = "https://www.terabox.com"
    found_cookie_header = ""
    verify_attempts = 0
    last_verify_err = ""
    cdp_connected = False
    cdp_misses = 0
    last_browser_ws = ""
    info: dict = {}

    try:
        while time.time() < deadline:
            time.sleep(1.0)

            browser_ws = None
            try:
                ver = requests.get(f"http://127.0.0.1:{port}/json/version", timeout=2).json()
                browser_ws = ver.get("webSocketDebuggerUrl")
            except Exception:
                browser_ws = None

            if not browser_ws:
                cdp_misses += 1
                # Edge may relaunch a child process on startup; only treat as closed
                # once CDP stops responding after having connected (or process exited).
                if cdp_connected and cdp_misses >= 3:
                    raise RuntimeError("Browser window was closed before login completed.")
                if not cdp_connected and proc.poll() is not None and (time.time() - start_ts) > 6.0 and cdp_misses >= 5:
                    raise RuntimeError("Browser window was closed before login completed.")
                continue

            cdp_misses = 0
            last_browser_ws = browser_ws
            if not cdp_connected:
                log.info("Connected to Edge CDP on port %d", port)
                cdp_connected = True

            try:
                targets = requests.get(f"http://127.0.0.1:{port}/json/list", timeout=2).json()
                for t in targets:
                    page_url = t.get("url", "")
                    if t.get("type") == "page" and ("terabox" in page_url or "1024tera" in page_url):
                        parsed = urllib.parse.urlparse(page_url)
                        if parsed.scheme and parsed.netloc:
                            found_domain = f"{parsed.scheme}://{parsed.netloc}"
                            break
            except Exception:
                pass

            try:
                cookies = _cdp_get_browser_cookies(browser_ws)
            except Exception as exc:
                log.warning("CDP Storage.getCookies error: %s", exc)
                continue

            tb_cookies = [
                c for c in cookies
                if any(d in c.get("domain", "") for d in ("terabox", "1024tera"))
            ]
            ndus_cookie = next((c for c in tb_cookies if c.get("name") == "ndus" and c.get("value")), None)
            if ndus_cookie:
                candidate_ndus = ndus_cookie["value"]
                cookie_map: dict[str, str] = {}
                for c in tb_cookies:
                    if c.get("name") and c.get("value"):
                        cookie_map[c["name"]] = c["value"]
                cookie_map["ndus"] = candidate_ndus
                candidate_hdr = "; ".join(f"{k}={v}" for k, v in cookie_map.items())

                log.info("Detected ndus cookie on domain %s; verifying session...", found_domain)
                if status_cb:
                    status_cb("Login detected! Verifying TeraBox session…")

                try:
                    info = verify_terabox_credentials(candidate_ndus, found_domain, candidate_hdr)
                    found_ndus = candidate_ndus
                    found_cookie_header = candidate_hdr
                    found_domain = info.get("domain", found_domain)
                    log.info("TeraBox session verified on %s", found_domain)
                    break
                except Exception as exc:
                    verify_attempts += 1
                    last_verify_err = str(exc)
                    log.warning("TeraBox verification attempt %d failed: %s", verify_attempts, exc)
                    if verify_attempts >= 4:
                        raise RuntimeError(
                            f"Captured ndus cookie, but TeraBox session check failed: {last_verify_err}"
                        )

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
        _cdp_close_browser(last_browser_ws)
        try:
            proc.terminate()
            proc.wait(timeout=2)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
        shutil.rmtree(profile_dir, ignore_errors=True)
