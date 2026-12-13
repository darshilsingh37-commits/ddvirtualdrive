"""Embedded local WebDAV bridge exposing TeraBox accounts over localhost for rclone/WinFsp."""

from __future__ import annotations

import io
import logging
import mimetypes
import os
import posixpath
import socket
import tempfile
import threading
import time
from typing import Any

from cheroot import wsgi
from wsgidav.dav_error import (
    HTTP_CONFLICT,
    HTTP_FORBIDDEN,
    HTTP_INTERNAL_ERROR,
    HTTP_NOT_FOUND,
    DAVError,
)
from wsgidav.dav_provider import DAVCollection, DAVNonCollection, DAVProvider
from wsgidav.wsgidav_app import WsgiDAVApp

from ddvirtualdrive.core.terabox_client import TeraBoxClient, TeraBoxError, TeraFile, normalize_path

log = logging.getLogger(__name__)


class TeraBoxSeekableStream(io.RawIOBase):
    """Seekable read-only stream backed by TeraBox HTTP Range requests."""

    def __init__(self, client: TeraBoxClient, tf: TeraFile) -> None:
        super().__init__()
        self._client = client
        self._tf = tf
        self._pos = 0
        self._resp = None
        self._stream_iter = None
        self._buf = bytearray()

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    def tell(self) -> int:
        return self._pos

    def seek(self, offset: int, whence: int = io.SEEK_SET) -> int:
        if whence == io.SEEK_SET:
            target = offset
        elif whence == io.SEEK_CUR:
            target = self._pos + offset
        elif whence == io.SEEK_END:
            target = self._tf.size + offset
        else:
            raise ValueError(f"Invalid whence: {whence}")

        target = max(0, target)
        if target != self._pos:
            self._reset_stream()
            self._pos = target
        return self._pos

    def _reset_stream(self) -> None:
        if self._resp is not None:
            try:
                self._resp.close()
            except Exception:
                pass
        self._resp = None
        self._stream_iter = None
        self._buf.clear()

    def _ensure_open(self) -> None:
        if self._resp is None:
            self._resp = self._client.open_download_stream(self._tf, start=self._pos)
            self._stream_iter = self._resp.iter_content(chunk_size=131072)

    def read(self, size: int = -1) -> bytes:
        if self._tf.size == 0 or self._pos >= self._tf.size:
            return b""
        if size == 0:
            return b""

        if size < 0:
            size = self._tf.size - self._pos

        self._ensure_open()
        assert self._stream_iter is not None

        while len(self._buf) < size:
            try:
                chunk = next(self._stream_iter)
                if chunk:
                    self._buf.extend(chunk)
            except StopIteration:
                break

        take = min(size, len(self._buf))
        out = bytes(self._buf[:take])
        del self._buf[:take]
        self._pos += len(out)
        return out

    def close(self) -> None:
        self._reset_stream()
        super().close()


class _TempUploadWriter:
    """Writable file wrapper that spools PUT content to a temp file and uploads on close."""

    def __init__(self, temp_path: str) -> None:
        self.temp_path = temp_path
        self._fh = open(temp_path, "wb")

    def write(self, data: bytes) -> int:
        return self._fh.write(data)

    def writelines(self, lines) -> None:
        for chunk in lines:
            self._fh.write(chunk)

    def flush(self) -> None:
        self._fh.flush()

    def close(self) -> None:
        if not self._fh.closed:
            self._fh.close()


def _split_mount_path(dav_path: str) -> tuple[str, str]:
    """Split '/account_key/sub/file' -> ('account_key', '/sub/file')."""
    clean = "/" + dav_path.strip("/")
    if clean == "/":
        return "", "/"
    parts = clean[1:].split("/", 1)
    account_key = parts[0]
    rel = "/" + parts[1] if len(parts) > 1 else "/"
    return account_key, normalize_path(rel)


class _RootCollection(DAVCollection):
    """Virtual WebDAV root listing connected TeraBox account roots."""

    def __init__(self, path: str, environ: dict, provider: TeraBoxDAVProvider) -> None:
        super().__init__(path, environ)
        self._provider = provider

    def get_member_names(self) -> list[str]:
        return self._provider.list_account_keys()

    def get_member(self, name: str):
        client = self._provider.get_client(name)
        if client is None:
            return None
        return TeraBoxCollection(f"/{name}", self.environ, self._provider, name, client, "/")


class TeraBoxCollection(DAVCollection):
    """Represents a directory inside a TeraBox account."""

    def __init__(
        self,
        path: str,
        environ: dict,
        provider: TeraBoxDAVProvider,
        account_key: str,
        client: TeraBoxClient,
        tb_path: str,
        tf: TeraFile | None = None,
    ) -> None:
        super().__init__(path, environ)
        self._provider = provider
        self._account_key = account_key
        self._client = client
        self._tb_path = normalize_path(tb_path)
        self._tf = tf
        self._entries_cache: dict[str, TeraFile] | None = None

    def _entries(self) -> dict[str, TeraFile]:
        if self._entries_cache is None:
            try:
                self._entries_cache = self._client.list_dir(self._tb_path)
            except TeraBoxError as exc:
                log.warning("list_dir failed on %s: %s", self._tb_path, exc)
                raise DAVError(HTTP_INTERNAL_ERROR, str(exc))
        return self._entries_cache

    def get_display_name(self) -> str:
        return posixpath.basename(self._tb_path) or self._account_key

    def support_modified(self) -> bool:
        return True

    def get_last_modified(self) -> float | None:
        if self._tf:
            return float(self._tf.mtime)
        return time.time()

    def get_creation_date(self) -> float | None:
        if self._tf:
            return float(self._tf.ctime)
        return time.time()

    def get_used_bytes(self) -> int | None:
        q = self._provider.get_cached_quota(self._account_key)
        return q.get("used") if q else None

    def get_available_bytes(self) -> int | None:
        q = self._provider.get_cached_quota(self._account_key)
        return q.get("free") if q else None

    def get_member_names(self) -> list[str]:
        return list(self._entries().keys())

    def get_member(self, name: str):
        tf = self._entries().get(name)
        if tf is None:
            return None
        child_dav = posixpath.join(self.path.rstrip("/"), name)
        if tf.isdir:
            return TeraBoxCollection(
                child_dav, self.environ, self._provider, self._account_key, self._client, tf.path, tf
            )
        return TeraBoxFileResource(
            child_dav, self.environ, self._provider, self._account_key, self._client, tf.path, tf
        )

    def create_empty_resource(self, name: str):
        child_dav = posixpath.join(self.path.rstrip("/"), name)
        child_tb = normalize_path(posixpath.join(self._tb_path, name))
        return TeraBoxFileResource(
            child_dav, self.environ, self._provider, self._account_key, self._client, child_tb, None
        )

    def create_collection(self, name: str):
        child_dav = posixpath.join(self.path.rstrip("/"), name)
        child_tb = normalize_path(posixpath.join(self._tb_path, name))
        try:
            tf = self._client.mkdir(child_tb)
            self._entries_cache = None
            return TeraBoxCollection(
                child_dav, self.environ, self._provider, self._account_key, self._client, child_tb, tf
            )
        except TeraBoxError as exc:
            raise DAVError(HTTP_CONFLICT, str(exc))

    def support_recursive_delete(self) -> bool:
        return True

    def handle_delete(self) -> bool:
        if self._tb_path == "/":
            raise DAVError(HTTP_FORBIDDEN, "Cannot delete account root")
        try:
            self._client.delete(self._tb_path)
            return True
        except TeraBoxError as exc:
            raise DAVError(HTTP_INTERNAL_ERROR, str(exc))

    def support_recursive_move(self, dest_path: str) -> bool:
        dst_acct, _ = _split_mount_path(dest_path)
        return dst_acct == self._account_key

    def handle_move(self, dest_path: str) -> bool:
        dst_acct, dst_tb = _split_mount_path(dest_path)
        if dst_acct != self._account_key or self._tb_path == "/":
            return False
        try:
            self._client.move(self._tb_path, dst_tb)
            return True
        except TeraBoxError as exc:
            raise DAVError(HTTP_INTERNAL_ERROR, str(exc))

    def handle_copy(self, dest_path: str, *, depth_infinity: bool) -> bool:
        dst_acct, dst_tb = _split_mount_path(dest_path)
        if dst_acct != self._account_key or self._tb_path == "/":
            return False
        try:
            self._client.copy(self._tb_path, dst_tb)
            return True
        except TeraBoxError as exc:
            raise DAVError(HTTP_INTERNAL_ERROR, str(exc))


class TeraBoxFileResource(DAVNonCollection):
    """Represents a file inside a TeraBox account."""

    def __init__(
        self,
        path: str,
        environ: dict,
        provider: TeraBoxDAVProvider,
        account_key: str,
        client: TeraBoxClient,
        tb_path: str,
        tf: TeraFile | None,
    ) -> None:
        super().__init__(path, environ)
        self._provider = provider
        self._account_key = account_key
        self._client = client
        self._tb_path = normalize_path(tb_path)
        self._tf = tf
        self._writer: _TempUploadWriter | None = None

    def get_display_name(self) -> str:
        return posixpath.basename(self._tb_path)

    def support_content_length(self) -> bool:
        return True

    def get_content_length(self) -> int | None:
        return self._tf.size if self._tf else 0

    def get_content_type(self) -> str:
        guess, _ = mimetypes.guess_type(self._tb_path)
        return guess or "application/octet-stream"

    def support_modified(self) -> bool:
        return True

    def get_last_modified(self) -> float | None:
        return float(self._tf.mtime) if self._tf else time.time()

    def get_creation_date(self) -> float | None:
        return float(self._tf.ctime) if self._tf else time.time()

    def support_etag(self) -> bool:
        return self._tf is not None

    def get_etag(self) -> str | None:
        if self._tf is None:
            return None
        return f"{self._tf.fs_id}-{self._tf.size}-{self._tf.mtime}"

    def support_ranges(self) -> bool:
        return True

    def get_content(self):
        if self._tf is None:
            raise DAVError(HTTP_NOT_FOUND, self._tb_path)
        return TeraBoxSeekableStream(self._client, self._tf)

    def begin_write(self, *, content_type: str | None = None):
        fd, temp_path = tempfile.mkstemp(prefix="ddvd_up_")
        os.close(fd)
        self._writer = _TempUploadWriter(temp_path)
        return self._writer

    def end_write(self, *, with_errors: bool) -> None:
        if self._writer is None:
            return
        temp_path = self._writer.temp_path
        try:
            self._writer.close()
            if not with_errors:
                self._tf = self._client.upload_file(temp_path, self._tb_path)
        except TeraBoxError as exc:
            raise DAVError(HTTP_INTERNAL_ERROR, str(exc))
        finally:
            self._writer = None
            try:
                if os.path.exists(temp_path):
                    os.remove(temp_path)
            except OSError:
                pass

    def handle_delete(self) -> bool:
        try:
            self._client.delete(self._tb_path)
            return True
        except TeraBoxError as exc:
            raise DAVError(HTTP_INTERNAL_ERROR, str(exc))

    def handle_move(self, dest_path: str) -> bool:
        dst_acct, dst_tb = _split_mount_path(dest_path)
        if dst_acct != self._account_key:
            return False
        try:
            self._client.move(self._tb_path, dst_tb)
            return True
        except TeraBoxError as exc:
            raise DAVError(HTTP_INTERNAL_ERROR, str(exc))

    def handle_copy(self, dest_path: str, *, depth_infinity: bool) -> bool:
        dst_acct, dst_tb = _split_mount_path(dest_path)
        if dst_acct != self._account_key:
            return False
        try:
            self._client.copy(self._tb_path, dst_tb)
            return True
        except TeraBoxError as exc:
            raise DAVError(HTTP_INTERNAL_ERROR, str(exc))


class TeraBoxDAVProvider(DAVProvider):
    """WsgiDAV provider routing '/<account_key>/...' to registered TeraBoxClient instances."""

    def __init__(self) -> None:
        super().__init__()
        self._lock = threading.RLock()
        self._clients: dict[str, TeraBoxClient] = {}
        self._quota_cache: dict[str, tuple[float, dict[str, int]]] = {}

    def register_client(self, account_key: str, client: TeraBoxClient) -> None:
        with self._lock:
            self._clients[account_key] = client
            self._quota_cache.pop(account_key, None)

    def unregister_client(self, account_key: str) -> None:
        with self._lock:
            self._clients.pop(account_key, None)
            self._quota_cache.pop(account_key, None)

    def list_account_keys(self) -> list[str]:
        with self._lock:
            return list(self._clients.keys())

    def get_client(self, account_key: str) -> TeraBoxClient | None:
        with self._lock:
            return self._clients.get(account_key)

    def get_cached_quota(self, account_key: str) -> dict[str, int] | None:
        now = time.time()
        with self._lock:
            cached = self._quota_cache.get(account_key)
            if cached and (now - cached[0]) < 120.0:
                return cached[1]
            client = self._clients.get(account_key)
        if not client:
            return None
        try:
            q = client.get_quota()
            with self._lock:
                self._quota_cache[account_key] = (now, q)
            return q
        except Exception:
            return cached[1] if cached else None

    def get_resource_inst(self, path: str, environ: dict):
        acct, tb_path = _split_mount_path(path)
        if not acct:
            return _RootCollection("/", environ, self)

        client = self.get_client(acct)
        if client is None:
            return None

        if tb_path == "/":
            return TeraBoxCollection(f"/{acct}", environ, self, acct, client, "/")

        tf = client.stat(tb_path)
        if tf is None:
            return None
        dav_path = f"/{acct}{tb_path}"
        if tf.isdir:
            return TeraBoxCollection(dav_path, environ, self, acct, client, tb_path, tf)
        return TeraBoxFileResource(dav_path, environ, self, acct, client, tb_path, tf)


class TeraBoxWebDAVServer:
    """Manages an in-process Cheroot + WsgiDAV server bound to 127.0.0.1."""

    def __init__(self) -> None:
        self.provider = TeraBoxDAVProvider()
        self._server: wsgi.Server | None = None
        self._thread: threading.Thread | None = None
        self._port: int = 0
        self._lock = threading.Lock()

    @property
    def port(self) -> int:
        return self._port

    @property
    def is_running(self) -> bool:
        return self._server is not None

    def start(self, port: int = 0) -> int:
        with self._lock:
            if self._server is not None:
                return self._port

            if port == 0:
                with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                    s.bind(("127.0.0.1", 0))
                    port = int(s.getsockname()[1])

            config = {
                "host": "127.0.0.1",
                "port": port,
                "provider_mapping": {"/": self.provider},
                "simple_dc": {"user_mapping": {"*": True}},
                "http_authenticator": {"domain_controller": None},
                "verbose": 0,
                "dir_browser": {"enable": False},
                "hotfixes": {"re_encode_path_info": False},
            }
            app = WsgiDAVApp(config)
            self._server = wsgi.Server(("127.0.0.1", port), app, numthreads=24)
            self._port = port
            self._thread = threading.Thread(
                target=self._server.start,
                daemon=True,
                name="terabox-webdav",
            )
            self._thread.start()
            log.info("TeraBox WebDAV bridge listening on http://127.0.0.1:%d/", port)
            return port

    def stop(self) -> None:
        with self._lock:
            if self._server is not None:
                try:
                    self._server.stop()
                except Exception as exc:
                    log.debug("WebDAV stop error: %s", exc)
                self._server = None
                self._port = 0

    def get_mount_url(self, account_key: str) -> str:
        if not self.is_running:
            self.start()
        return f"http://127.0.0.1:{self._port}/{account_key}"
