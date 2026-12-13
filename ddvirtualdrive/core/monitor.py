"""Performance monitor — tracks cloud transfer speed, disk throughput, cache size, and uptime."""

from __future__ import annotations

import os
import threading
import time
from dataclasses import dataclass

import psutil

from ddvirtualdrive.core.config import Config
from ddvirtualdrive.core.drive_mount import DriveMountManager


@dataclass
class StatsSnapshot:
    timestamp: float = 0.0
    read_speed_mbps: float = 0.0
    write_speed_mbps: float = 0.0
    cloud_speed_mbps: float = 0.0
    active_transfers: int = 0
    cache_used_bytes: int = 0
    cache_max_bytes: int = 0
    cache_used_percent: float = 0.0
    uptime_seconds: int = 0
    total_read_bytes: int = 0
    total_write_bytes: int = 0


class PerformanceMonitor:
    """Samples live mount & local VFS cache statistics every second."""

    def __init__(self, config: Config, mount_mgr: DriveMountManager) -> None:
        self.cfg = config
        self.mount_mgr = mount_mgr
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._running = False
        self._start_time = time.time()
        self._last_sample_time = self._start_time
        self._last_io_read = 0
        self._last_io_write = 0
        self._total_read = 0
        self._total_write = 0
        self.current_stats = StatsSnapshot()

    def start(self) -> None:
        with self._lock:
            if self._running:
                return
            self._running = True
            self._stop_event.clear()
            self._start_time = time.time()
            self._last_sample_time = self._start_time
            threading.Thread(target=self._loop, daemon=True, name="ddvd-monitor").start()

    def stop(self) -> None:
        with self._lock:
            self._running = False
            self._stop_event.set()

    def get_stats(self) -> StatsSnapshot:
        with self._lock:
            return self.current_stats

    def _get_cache_size(self) -> int:
        cache_dir = self.cfg.get_cache_dir()
        total = 0
        try:
            if cache_dir.exists():
                for root, _, files in os.walk(cache_dir):
                    for fn in files:
                        try:
                            total += os.path.getsize(os.path.join(root, fn))
                        except OSError:
                            pass
        except Exception:
            pass
        return total

    def _loop(self) -> None:
        try:
            io = psutil.disk_io_counters()
            if io:
                self._last_io_read = io.read_bytes
                self._last_io_write = io.write_bytes
        except Exception:
            pass

        cache_tick = 0
        cached_bytes = self._get_cache_size()

        while not self._stop_event.is_set():
            self._stop_event.wait(2.0)
            if self._stop_event.is_set():
                break

            if not self.mount_mgr.is_any_mounted():
                continue

            now = time.time()
            elapsed = max(0.1, now - self._last_sample_time)

            read_mbps = 0.0
            write_mbps = 0.0
            try:
                io = psutil.disk_io_counters()
                if io:
                    dr = max(0, io.read_bytes - self._last_io_read)
                    dw = max(0, io.write_bytes - self._last_io_write)
                    self._last_io_read = io.read_bytes
                    self._last_io_write = io.write_bytes
                    self._total_read += dr
                    self._total_write += dw
                    read_mbps = (dr / elapsed) / (1024 * 1024)
                    write_mbps = (dw / elapsed) / (1024 * 1024)
            except Exception:
                pass

            rc = self.mount_mgr.get_rc_stats()
            cloud_mbps = rc["speed_bps"] / (1024 * 1024)

            cache_tick += 1
            if cache_tick >= 15:
                cached_bytes = self._get_cache_size()
                cache_tick = 0

            cache_max = int(self.cfg.get("cache_size_gb", 50)) * (1024**3)
            pct = (cached_bytes / cache_max * 100.0) if cache_max > 0 else 0.0

            snap = StatsSnapshot(
                timestamp=now,
                read_speed_mbps=round(read_mbps, 2),
                write_speed_mbps=round(write_mbps, 2),
                cloud_speed_mbps=round(cloud_mbps, 2),
                active_transfers=rc["active_transfers"],
                cache_used_bytes=cached_bytes,
                cache_max_bytes=cache_max,
                cache_used_percent=round(min(100.0, pct), 1),
                uptime_seconds=int(now - self._start_time),
                total_read_bytes=self._total_read,
                total_write_bytes=self._total_write,
            )
            with self._lock:
                self.current_stats = snap
            self._last_sample_time = now
