"""Performance monitor — tracks per-mount virtual drive I/O, cloud sync throughput, and SSD cache usage."""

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
    """Samples live mount process I/O & local VFS cache statistics in the background."""

    def __init__(self, config: Config, mount_mgr: DriveMountManager) -> None:
        self.cfg = config
        self.mount_mgr = mount_mgr
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._running = False
        self._start_time = time.time()
        self._last_sample_time = self._start_time
        self._proc_io_prev: dict[int, tuple[int, int]] = {}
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

    def _sample_mount_io(self) -> tuple[int, int]:
        """Measure actual bytes read/written by active rclone mount processes."""
        pids = self.mount_mgr.get_active_pids()
        alive_set = set(pids)
        for stale in [p for p in self._proc_io_prev if p not in alive_set]:
            self._proc_io_prev.pop(stale, None)

        delta_r = 0
        delta_w = 0
        for pid in pids:
            try:
                io = psutil.Process(pid).io_counters()
                cur_r = int(io.read_bytes)
                cur_w = int(io.write_bytes)
                prev = self._proc_io_prev.get(pid)
                if prev is not None:
                    delta_r += max(0, cur_r - prev[0])
                    delta_w += max(0, cur_w - prev[1])
                self._proc_io_prev[pid] = (cur_r, cur_w)
            except (psutil.NoSuchProcess, psutil.AccessDenied, OSError):
                self._proc_io_prev.pop(pid, None)
        return delta_r, delta_w

    def _loop(self) -> None:
        cache_tick = 14
        cached_bytes = self._get_cache_size()

        while not self._stop_event.is_set():
            self._stop_event.wait(2.0)
            if self._stop_event.is_set():
                break

            now = time.time()
            elapsed = max(0.2, now - self._last_sample_time)
            self._last_sample_time = now

            if not self.mount_mgr.is_any_mounted():
                self._proc_io_prev.clear()
                with self._lock:
                    cache_max = int(self.cfg.get("cache_size_gb", 50)) * (1024**3)
                    pct = (cached_bytes / cache_max * 100.0) if cache_max > 0 else 0.0
                    self.current_stats = StatsSnapshot(
                        timestamp=now,
                        cache_used_bytes=cached_bytes,
                        cache_max_bytes=cache_max,
                        cache_used_percent=round(min(100.0, pct), 1),
                        uptime_seconds=int(now - self._start_time),
                    )
                continue

            dr, dw = self._sample_mount_io()
            self._total_read += dr
            self._total_write += dw
            read_mbps = (dr / elapsed) / (1024 * 1024)
            write_mbps = (dw / elapsed) / (1024 * 1024)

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
