"""TeraBox Web API client — directory listing, streaming range downloads, chunked uploads, and file operations."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import posixpath
import re
import threading
import time
import urllib.parse
from dataclasses import dataclass
from typing import Any, Iterator

import requests
from requests.adapters import HTTPAdapter

log = logging.getLogger(__name__)

APP_ID = "250528"
CHUNK_SIZE = 4 * 1024 * 1024  # 4 MB PCS block size

DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

CANDIDATE_DOMAINS = [
    "https://www.terabox.com",
    "https://www.1024terabox.com",
    "https://dm.1024terabox.com",
    "https://www.1024tera.com",
    "https://dm.terabox.com",
]


class TeraBoxError(RuntimeError):
    """Raised when a TeraBox API call fails."""

    def __init__(self, message: str, errno: int | None = None) -> None:
        super().__init__(message)
        self.errno = errno


@dataclass
class TeraFile:
    fs_id: int
    path: str
    name: str
    size: int
    isdir: bool
    mtime: int
    ctime: int
    md5: str = ""
    dlink: str = ""


def normalize_path(path: str) -> str:
    """Normalize a TeraBox virtual path to POSIX style starting with '/'."""
    p = path.replace("\\", "/").strip()
    if not p.startswith("/"):
        p = "/" + p
    p = posixpath.normpath(p)
    if p == ".":
        return "/"
    return p


class TeraBoxClient:
    """Thread-safe TeraBox web client backed by session cookies (ndus)."""

    def __init__(
        self,
        ndus: str,
        domain: str = "https://www.terabox.com",
        cookie_header: str = "",
    ) -> None:
        self.ndus = ndus.strip()
        self.base_url = domain.rstrip("/") or "https://www.terabox.com"
        self.cookie_header = cookie_header.strip()

        self.js_token = ""
        self.bdstoken = ""
        self.uk = ""
        self._upload_host = "https://c-jp.terabox.com"

        self._lock = threading.RLock()
        self._local = threading.local()
        self._dir_cache: dict[str, tuple[float, dict[str, TeraFile]]] = {}
        self._dir_cache_ttl = 30.0
        self._dlink_cache: dict[int, tuple[float, str]] = {}
        self._dlink_cache_ttl = 900.0  # 15 min

    @property
    def session(self) -> requests.Session:
        """Return a thread-local keep-alive Session so concurrent WebDAV workers never contend."""
        sess = getattr(self._local, "session", None)
        if sess is None:
            sess = requests.Session()
            adapter = HTTPAdapter(pool_connections=16, pool_maxsize=32)
            sess.mount("https://", adapter)
            sess.mount("http://", adapter)
            sess.headers.update({"User-Agent": DEFAULT_UA})
            if self.cookie_header:
                for part in self.cookie_header.split(";"):
                    if "=" in part:
                        k, v = part.strip().split("=", 1)
                        if k and v:
                            sess.cookies.set(k.strip(), v.strip())
            if self.ndus:
                sess.cookies.set("ndus", self.ndus)
            self._local.session = sess
        return sess

    def _apply_cookies(self) -> None:
        self._local = threading.local()

    def _headers(self, referer: str | None = None) -> dict[str, str]:
        return {
            "User-Agent": DEFAULT_UA,
            "Origin": self.base_url,
            "Referer": referer or f"{self.base_url}/main",
            "Accept": "application/json, text/plain, */*",
        }

    def _dp_logid(self) -> str:
        return str(int(time.time() * 1000)) + "0001"

    def _common_params(self, include_tokens: bool = True) -> dict[str, str]:
        params = {
            "app_id": APP_ID,
            "web": "1",
            "channel": "dubox",
            "clienttype": "0",
            "dp-logid": self._dp_logid(),
        }
        if include_tokens:
            if self.js_token:
                params["jsToken"] = self.js_token
            if self.bdstoken:
                params["bdstoken"] = self.bdstoken
        return params

    # ── Session & Quota ─────────────────────────────────────────────────
    def init_session(self) -> dict[str, Any]:
        """Connect to TeraBox, resolve active domain redirect, extract jsToken & bdstoken."""
        with self._lock:
            domains = [self.base_url] + [d for d in CANDIDATE_DOMAINS if d != self.base_url]
            last_err: Exception | None = None

            for dom in domains:
                try:
                    resp = self.session.get(
                        f"{dom}/main",
                        headers={"User-Agent": DEFAULT_UA},
                        timeout=20,
                        allow_redirects=True,
                    )
                    if resp.status_code >= 400:
                        continue

                    parsed = urllib.parse.urlparse(resp.url)
                    if parsed.scheme and parsed.netloc:
                        self.base_url = f"{parsed.scheme}://{parsed.netloc}"

                    html = resp.text
                    self._extract_tokens_from_html(html)

                    if not self.bdstoken:
                        self._fetch_template_tokens()

                    quota = self.get_quota()
                    return {
                        "domain": self.base_url,
                        "js_token": self.js_token,
                        "bdstoken": self.bdstoken,
                        "uk": self.uk,
                        "quota": quota,
                    }
                except Exception as exc:
                    last_err = exc
                    log.debug("Domain %s init failed: %s", dom, exc)

            raise TeraBoxError(f"Unable to connect to TeraBox account: {last_err}")

    def _extract_tokens_from_html(self, html: str) -> None:
        # jsToken often appears inside window.jsToken = fn("...") or URL-encoded fn%28%22...%22%29
        patterns_js = [
            r'fn%28%22([0-9A-Za-z]+)%22%29',
            r'fn\("([0-9A-Za-z]+)"\)',
            r'"jsToken"\s*:\s*"([0-9A-Za-z]+)"',
            r'jsToken\s*=\s*["\']([0-9A-Za-z]+)["\']',
        ]
        for pat in patterns_js:
            m = re.search(pat, html)
            if m:
                self.js_token = m.group(1)
                break

        m_bds = re.search(r'"bdstoken"\s*:\s*"([0-9A-Za-z]+)"', html)
        if m_bds:
            self.bdstoken = m_bds.group(1)

        m_uk = re.search(r'"uk"\s*:\s*(\d+)', html)
        if m_uk:
            self.uk = m_uk.group(1)

    def _fetch_template_tokens(self) -> None:
        try:
            r = self.session.get(
                f"{self.base_url}/api/gettemplatevariable",
                params={
                    **self._common_params(include_tokens=False),
                    "fields": json.dumps(["bdstoken", "token", "uk"]),
                },
                headers=self._headers(),
                timeout=15,
            )
            data = r.json()
            if data.get("errno") == 0:
                res = data.get("result", {})
                self.bdstoken = res.get("bdstoken", self.bdstoken) or self.bdstoken
                self.uk = str(res.get("uk", self.uk) or self.uk)
        except Exception as exc:
            log.debug("gettemplatevariable fallback failed: %s", exc)

    def _api_request(
        self,
        method: str,
        endpoint: str,
        *,
        params: dict[str, Any] | None = None,
        data: Any = None,
        files: Any = None,
        timeout: int = 30,
        retry_auth: bool = True,
    ) -> dict[str, Any]:
        url = endpoint if endpoint.startswith("http") else f"{self.base_url}{endpoint}"
        q = self._common_params()
        if params:
            q.update(params)

        resp = self.session.request(
            method,
            url,
            params=q,
            data=data,
            files=files,
            headers=self._headers(),
            timeout=timeout,
        )
        resp.raise_for_status()
        payload = resp.json()
        errno = payload.get("errno", 0)
        if errno in (-6, 2, -9) and retry_auth:
            # Token or session check refresh
            log.info("Refreshing TeraBox tokens after errno=%s", errno)
            self.init_session()
            return self._api_request(
                method,
                endpoint,
                params=params,
                data=data,
                files=files,
                timeout=timeout,
                retry_auth=False,
            )
        if errno != 0:
            raise TeraBoxError(
                f"TeraBox API error on {endpoint}: errno={errno} ({payload.get('errmsg', payload)})",
                errno=errno,
            )
        return payload

    def get_quota(self) -> dict[str, int]:
        """Return total, used, and free bytes on TeraBox."""
        data = self._api_request(
            "GET",
            "/api/quota",
            params={"checkexpire": "1", "checkfree": "1"},
            retry_auth=False,
        )
        total = int(data.get("total", 0))
        used = int(data.get("used", 0))
        return {"total": total, "used": used, "free": max(0, total - used)}

    # ── Directory Listing & Metadata ────────────────────────────────────
    def invalidate_cache(self, path: str | None = None) -> None:
        with self._lock:
            if path is None:
                self._dir_cache.clear()
                return
            norm = normalize_path(path)
            parent = posixpath.dirname(norm) or "/"
            self._dir_cache.pop(norm, None)
            self._dir_cache.pop(parent, None)

    def _cache_upsert(self, tf: TeraFile) -> None:
        """Update parent directory cache in place so batch copies/mkdirs avoid extra /api/list calls."""
        parent = posixpath.dirname(tf.path) or "/"
        with self._lock:
            cached = self._dir_cache.get(parent)
            if cached is not None:
                ts, entries = cached
                entries[tf.name] = tf
                self._dir_cache[parent] = (ts, entries)

    def _cache_remove(self, path: str) -> None:
        """Remove a deleted/moved path from cached directories in place."""
        norm = normalize_path(path)
        parent = posixpath.dirname(norm) or "/"
        name = posixpath.basename(norm)
        with self._lock:
            self._dir_cache.pop(norm, None)
            prefix = norm.rstrip("/") + "/"
            for k in [k for k in self._dir_cache if k.startswith(prefix)]:
                self._dir_cache.pop(k, None)
            cached = self._dir_cache.get(parent)
            if cached is not None:
                ts, entries = cached
                entries.pop(name, None)
                self._dir_cache[parent] = (ts, entries)

    def list_dir(self, dir_path: str = "/", use_cache: bool = True) -> dict[str, TeraFile]:
        """List entries inside a directory; returns {filename: TeraFile}."""
        norm = normalize_path(dir_path)
        now = time.time()
        if use_cache:
            with self._lock:
                cached = self._dir_cache.get(norm)
                if cached and (now - cached[0]) < self._dir_cache_ttl:
                    return dict(cached[1])

        entries: dict[str, TeraFile] = {}
        page = 1
        page_size = 500
        while True:
            data = self._api_request(
                "GET",
                "/api/list",
                params={
                    "dir": norm,
                    "num": str(page_size),
                    "page": str(page),
                    "order": "name",
                    "desc": "0",
                    "showempty": "0",
                },
            )
            items = data.get("list") or []
            for item in items:
                name = str(item.get("server_filename", ""))
                if not name:
                    continue
                fs_id = int(item.get("fs_id", 0))
                dlink = str(item.get("dlink", "") or "")
                tf = TeraFile(
                    fs_id=fs_id,
                    path=normalize_path(item.get("path") or posixpath.join(norm, name)),
                    name=name,
                    size=int(item.get("size", 0)),
                    isdir=bool(int(item.get("isdir", 0))),
                    mtime=int(item.get("server_mtime", item.get("local_mtime", int(now)))),
                    ctime=int(item.get("server_ctime", item.get("local_ctime", int(now)))),
                    md5=str(item.get("md5", "") or ""),
                    dlink=dlink,
                )
                entries[name] = tf
                if dlink and fs_id:
                    with self._lock:
                        self._dlink_cache[fs_id] = (now, dlink)

            if len(items) < page_size:
                break
            page += 1

        with self._lock:
            self._dir_cache[norm] = (time.time(), dict(entries))
        return entries

    def stat(self, path: str) -> TeraFile | None:
        """Return TeraFile metadata for a path, or None if not found."""
        norm = normalize_path(path)
        if norm == "/":
            return TeraFile(
                fs_id=0,
                path="/",
                name="",
                size=0,
                isdir=True,
                mtime=int(time.time()),
                ctime=int(time.time()),
            )
        parent = posixpath.dirname(norm) or "/"
        name = posixpath.basename(norm)
        try:
            siblings = self.list_dir(parent)
            return siblings.get(name)
        except TeraBoxError as exc:
            if exc.errno in (-9, -7):
                return None
            raise

    # ── Streaming Downloads (Range-capable) ─────────────────────────────
    def get_download_urls(self, tf: TeraFile, force_refresh: bool = False) -> list[str]:
        now = time.time()
        cache_key = tf.fs_id or hash(tf.path)
        if not force_refresh:
            with self._lock:
                cached = self._dlink_cache.get(cache_key)
                if cached and (now - cached[0]) < 600.0:
                    return list(cached[1]) if isinstance(cached[1], list) else [cached[1]]

        urls: list[str] = []
        # Primary: PCS locatedownload returns regional CDN mirrors (e.g. kul-ddata.1024terabox.com)
        try:
            r = self.session.get(
                f"{self.base_url}/rest/2.0/pcs/file",
                params={
                    **self._common_params(),
                    "method": "locatedownload",
                    "path": tf.path,
                },
                headers=self._headers(),
                timeout=15,
            )
            if r.status_code == 200:
                payload = r.json()
                for entry in payload.get("urls") or []:
                    u = entry.get("url") if isinstance(entry, dict) else str(entry)
                    if u:
                        urls.append(str(u))
        except Exception as exc:
            log.debug("locatedownload failed for %s: %s", tf.path, exc)

        # Fallback: filemetas using target=[path]
        if not urls:
            try:
                data = self._api_request(
                    "GET",
                    "/api/filemetas",
                    params={
                        "dlink": "1",
                        "blocks": "0",
                        "target": json.dumps([tf.path]),
                    },
                )
                info = data.get("info") or []
                if info and info[0].get("dlink"):
                    urls.append(str(info[0]["dlink"]))
            except Exception as exc:
                log.debug("filemetas target fallback failed for %s: %s", tf.path, exc)

        if not urls and tf.dlink:
            urls.append(tf.dlink)

        if not urls:
            raise TeraBoxError(f"No download link returned for {tf.path}")

        with self._lock:
            self._dlink_cache[cache_key] = (now, urls)  # type: ignore[assignment]
        return urls

    def open_download_stream(
        self,
        tf: TeraFile,
        start: int = 0,
        end: int | None = None,
    ) -> requests.Response:
        """Open a streaming HTTP response for the given byte range."""
        last_err: Exception | None = None
        for force in (False, True):
            urls = self.get_download_urls(tf, force_refresh=force)
            headers = {
                "User-Agent": DEFAULT_UA,
                "Referer": f"{self.base_url}/main",
            }
            if start > 0 or end is not None:
                end_part = "" if end is None else str(end)
                headers["Range"] = f"bytes={start}-{end_part}"

            for u in urls:
                try:
                    resp = self.session.get(
                        u,
                        headers=headers,
                        stream=True,
                        timeout=(10, 45),
                        allow_redirects=True,
                    )
                    if resp.status_code in (200, 206):
                        return resp
                    status = resp.status_code
                    resp.close()
                    last_err = TeraBoxError(f"HTTP {status} from {u}")
                except Exception as exc:
                    last_err = exc
                    log.debug("Download mirror %s failed: %s", u.split("/")[2] if "/" in u else u, exc)

        raise TeraBoxError(f"Failed to stream {tf.path}: {last_err}")

    # ── Chunked Uploads ─────────────────────────────────────────────────
    def _locate_upload_host(self, upload_id: str = "") -> str:
        try:
            params: dict[str, Any] = {
                "method": "locateupload",
                "appid": APP_ID,
            }
            if upload_id:
                params["upload_id"] = upload_id
            r = self.session.get(
                f"{self.base_url}/rest/2.0/pcs/file",
                params={**self._common_params(), **params},
                headers=self._headers(),
                timeout=15,
            )
            data = r.json()
            candidates: list[str] = []
            if data.get("host"):
                candidates.append(str(data["host"]))
            for key in ("server", "servers"):
                for s in data.get(key) or []:
                    srv = s.get("server") if isinstance(s, dict) else str(s)
                    if srv:
                        candidates.append(str(srv))
            for srv in candidates:
                if not srv.startswith("http"):
                    srv = f"https://{srv}"
                self._upload_host = srv.rstrip("/")
                return self._upload_host
        except Exception as exc:
            log.debug("locateupload fallback: %s", exc)
        if "1024terabox.com" in self.base_url:
            return "https://c-jp.1024terabox.com"
        return self._upload_host

    def upload_file(self, local_path: str | os.PathLike[str], remote_path: str) -> TeraFile:
        """Upload a local file to TeraBox using precreate -> superfile2 -> create."""
        norm = normalize_path(remote_path)
        file_size = os.path.getsize(local_path)

        block_list: list[str] = []
        if file_size == 0:
            block_list = [hashlib.md5(b"").hexdigest()]
        else:
            with open(local_path, "rb") as f:
                while True:
                    chunk = f.read(CHUNK_SIZE)
                    if not chunk:
                        break
                    block_list.append(hashlib.md5(chunk).hexdigest())

        pre = self._api_request(
            "POST",
            "/api/precreate",
            data={
                "path": norm,
                "size": str(file_size),
                "isdir": "0",
                "autoinit": "1",
                "rtype": "3",  # overwrite existing
                "block_list": json.dumps(block_list),
                "local_mtime": str(int(os.path.getmtime(local_path))),
            },
            timeout=60,
        )

        upload_id = str(pre.get("uploadid", "") or "")
        return_type = int(pre.get("return_type", 1) or 1)

        if return_type != 2 and upload_id:
            upload_host = self._locate_upload_host(upload_id)
            with open(local_path, "rb") as f:
                for idx in range(len(block_list)):
                    chunk = f.read(CHUNK_SIZE) if file_size > 0 else b""
                    up_params = {
                        "method": "upload",
                        "app_id": APP_ID,
                        "channel": "dubox",
                        "clienttype": "0",
                        "web": "1",
                        "path": norm,
                        "uploadid": upload_id,
                        "partseq": str(idx),
                    }
                    up_resp = self.session.post(
                        f"{upload_host}/rest/2.0/pcs/superfile2",
                        params=up_params,
                        files={"file": ("blob", chunk, "application/octet-stream")},
                        headers={
                            "User-Agent": DEFAULT_UA,
                            "Origin": self.base_url,
                            "Referer": f"{self.base_url}/main",
                        },
                        timeout=300,
                    )
                    up_resp.raise_for_status()
                    up_json = up_resp.json()
                    if up_json.get("error_code"):
                        raise TeraBoxError(
                            f"Chunk upload failed (part {idx}): {up_json}"
                        )

        create_data: dict[str, Any] = {
            "path": norm,
            "size": str(file_size),
            "isdir": "0",
            "rtype": "3",
            "block_list": json.dumps(block_list),
        }
        if upload_id:
            create_data["uploadid"] = upload_id

        created = self._api_request(
            "POST",
            "/api/create",
            data=create_data,
            timeout=60,
        )

        now = int(time.time())
        tf = TeraFile(
            fs_id=int(created.get("fs_id", 0)),
            path=normalize_path(created.get("path", norm)),
            name=posixpath.basename(norm),
            size=int(created.get("size", file_size)),
            isdir=False,
            mtime=int(created.get("mtime", now)),
            ctime=int(created.get("ctime", now)),
            md5=str(created.get("md5", "")),
        )
        self._cache_upsert(tf)
        return tf

    # ── Directory & File Management ─────────────────────────────────────
    def mkdir(self, remote_path: str) -> TeraFile:
        norm = normalize_path(remote_path)
        created = self._api_request(
            "POST",
            "/api/create",
            data={
                "path": norm,
                "isdir": "1",
                "rtype": "1",
                "block_list": "[]",
            },
        )
        now = int(time.time())
        tf = TeraFile(
            fs_id=int(created.get("fs_id", 0)),
            path=norm,
            name=posixpath.basename(norm),
            size=0,
            isdir=True,
            mtime=int(created.get("mtime", now)),
            ctime=int(created.get("ctime", now)),
        )
        self._cache_upsert(tf)
        return tf

    def _filemanager(self, opera: str, filelist: list[Any]) -> dict[str, Any]:
        res = self._api_request(
            "POST",
            "/api/filemanager",
            params={
                "opera": opera,
                "async": "0",
                "onnest": "fail",
            },
            data={"filelist": json.dumps(filelist)},
            timeout=60,
        )
        info = res.get("info") or []
        for entry in info:
            if isinstance(entry, dict) and entry.get("errno", 0) != 0:
                raise TeraBoxError(
                    f"TeraBox {opera} failed: {entry}",
                    errno=int(entry["errno"]),
                )
        return res

    def delete(self, remote_path: str) -> None:
        norm = normalize_path(remote_path)
        self._filemanager("delete", [norm])
        self._cache_remove(norm)

    def rename(self, remote_path: str, new_name: str) -> None:
        norm = normalize_path(remote_path)
        self._filemanager("rename", [{"path": norm, "newname": new_name}])
        parent = posixpath.dirname(norm) or "/"
        old_name = posixpath.basename(norm)
        new_path = normalize_path(posixpath.join(parent, new_name))
        with self._lock:
            cached = self._dir_cache.get(parent)
            if cached is not None:
                ts, entries = cached
                old_tf = entries.pop(old_name, None)
                if old_tf is not None:
                    old_tf.name = new_name
                    old_tf.path = new_path
                    entries[new_name] = old_tf
                self._dir_cache[parent] = (ts, entries)
            self._dir_cache.pop(norm, None)

    def move(self, src_path: str, dest_path: str) -> None:
        src = normalize_path(src_path)
        dst = normalize_path(dest_path)
        src_dir = posixpath.dirname(src) or "/"
        dst_dir = posixpath.dirname(dst) or "/"
        dst_name = posixpath.basename(dst)

        if src_dir == dst_dir:
            self.rename(src, dst_name)
            return

        self._filemanager(
            "move",
            [
                {
                    "path": src,
                    "dest": dst_dir,
                    "newname": dst_name,
                    "ondup": "overwrite",
                }
            ],
        )
        self._cache_remove(src)
        self.invalidate_cache(dst)

    def copy(self, src_path: str, dest_path: str) -> None:
        src = normalize_path(src_path)
        dst = normalize_path(dest_path)
        dst_dir = posixpath.dirname(dst) or "/"
        dst_name = posixpath.basename(dst)

        self._filemanager(
            "copy",
            [
                {
                    "path": src,
                    "dest": dst_dir,
                    "newname": dst_name,
                    "ondup": "overwrite",
                }
            ],
        )
        self.invalidate_cache(dst)
