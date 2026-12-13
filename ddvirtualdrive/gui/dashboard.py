"""Dashboard view — smooth zero-jank drive controls, TeraBox quota, and live telemetry."""

from __future__ import annotations

import threading
import customtkinter as ctk

from ddvirtualdrive.core.config import Config
from ddvirtualdrive.core.drive_mount import DriveMountManager, MountStatus
from ddvirtualdrive.core.monitor import PerformanceMonitor
from ddvirtualdrive.core.rclone_manager import PROVIDERS
from ddvirtualdrive.core.startup import install_winfsp_via_winget, is_winfsp_installed, open_in_explorer
from ddvirtualdrive.core.terabox_client import TeraBoxClient
from ddvirtualdrive.gui import theme


def _fmt_bytes(num: int) -> str:
    if num <= 0:
        return "0 GB"
    gb = num / (1024**3)
    if gb >= 1024:
        return f"{gb / 1024:.2f} TB"
    if gb >= 1:
        return f"{gb:.1f} GB"
    return f"{num / (1024**2):.1f} MB"


class DashboardView(ctk.CTkFrame):
    def __init__(
        self,
        master: ctk.CTkBaseClass,
        config: Config,
        mount_mgr: DriveMountManager,
        monitor: PerformanceMonitor,
        on_go_setup=None,
        **kwargs,
    ) -> None:
        super().__init__(master, fg_color="transparent", **kwargs)
        self.cfg = config
        self.mount_mgr = mount_mgr
        self.monitor = monitor
        self.on_go_setup = on_go_setup

        self._quota_cache: dict[str, dict[str, int]] = {}
        self._drive_widgets: dict[str, dict] = {}
        self._rendered_keys: tuple[str, ...] = ()
        self._cached_winfsp_ok: bool | None = None
        self._cached_rclone_ver: str = ""
        self._env_tick: int = 0
        self._last_env_text: str = ""
        self._last_metrics: tuple = ()
        self._last_drive_states: dict[str, tuple] = {}

        self._build_ui()
        self.refresh_drives_list()
        self._refresh_stats()

    def _build_ui(self) -> None:
        # Top Hero Bar
        hero = ctk.CTkFrame(
            self,
            fg_color=theme.BG_CARD,
            corner_radius=14,
            border_width=1,
            border_color=theme.BORDER_COLOR,
        )
        hero.pack(fill="x", padx=24, pady=(20, 14))

        hero_left = ctk.CTkFrame(hero, fg_color="transparent")
        hero_left.pack(side="left", padx=20, pady=18, fill="x", expand=True)

        self.env_badge = ctk.CTkLabel(
            hero_left,
            text="● Initializing engine…",
            font=(theme.FONT_MAIN, 12, "bold"),
            text_color=theme.ACCENT_CYAN,
        )
        self.env_badge.pack(anchor="w")

        ctk.CTkLabel(
            hero_left,
            text="Virtual Drive Control Center",
            font=(theme.FONT_MAIN, 21, "bold"),
            text_color=theme.TEXT_TITLE,
        ).pack(anchor="w", pady=(3, 4))

        ctk.CTkLabel(
            hero_left,
            text="Persistent local Windows drives backed by high-speed SSD VFS caching.",
            font=(theme.FONT_MAIN, 12),
            text_color=theme.TEXT_MUTED,
        ).pack(anchor="w")

        hero_btns = ctk.CTkFrame(hero, fg_color="transparent")
        hero_btns.pack(side="right", padx=20, pady=18)

        self.btn_winfsp = ctk.CTkButton(
            hero_btns,
            text="Install WinFsp",
            font=(theme.FONT_MAIN, 12, "bold"),
            width=128,
            height=38,
            corner_radius=10,
            fg_color=theme.ACCENT_YELLOW,
            text_color="#111111",
            hover_color="#d97706",
            command=self._install_winfsp,
        )

        self.btn_mount_all = ctk.CTkButton(
            hero_btns,
            text="Mount All",
            font=(theme.FONT_MAIN, 13, "bold"),
            width=120,
            height=40,
            corner_radius=10,
            fg_color=theme.ACCENT_PURPLE,
            hover_color=theme.ACCENT_PURPLE_HOVER,
            command=self._mount_all,
        )
        self.btn_mount_all.pack(side="left", padx=(0, 8))

        self.btn_unmount_all = ctk.CTkButton(
            hero_btns,
            text="Unmount All",
            font=(theme.FONT_MAIN, 13, "bold"),
            width=120,
            height=40,
            corner_radius=10,
            fg_color=theme.BG_INPUT,
            hover_color=theme.ACCENT_RED,
            command=self._unmount_all,
        )
        self.btn_unmount_all.pack(side="left")

        # Configured Virtual Drives Header
        drives_header = ctk.CTkFrame(self, fg_color="transparent")
        drives_header.pack(fill="x", padx=24, pady=(2, 8))

        ctk.CTkLabel(
            drives_header,
            text="Configured Virtual Drives",
            font=(theme.FONT_MAIN, 15, "bold"),
            text_color=theme.TEXT_TITLE,
        ).pack(side="left")

        ctk.CTkButton(
            drives_header,
            text="+ Add Cloud Drive",
            font=(theme.FONT_MAIN, 12, "bold"),
            height=32,
            corner_radius=8,
            fg_color=theme.BG_INPUT,
            hover_color=theme.ACCENT_PURPLE,
            command=lambda: self.on_go_setup() if self.on_go_setup else None,
        ).pack(side="right")

        self.drives_scroll = ctk.CTkScrollableFrame(
            self,
            fg_color=theme.BG_CARD,
            corner_radius=14,
            border_width=1,
            border_color=theme.BORDER_COLOR,
            height=230,
        )
        self.drives_scroll.pack(fill="both", expand=True, padx=24, pady=(0, 14))

        # Live Telemetry Metrics Row
        metrics_row = ctk.CTkFrame(self, fg_color="transparent")
        metrics_row.pack(fill="x", padx=24, pady=(0, 18))

        self.read_card = self._metric_card(metrics_row, "VIRTUAL READ", "0.0 MB/s", "App & Explorer reads", theme.ACCENT_CYAN)
        self.read_card.pack(side="left", fill="both", expand=True, padx=(0, 6))

        self.write_card = self._metric_card(metrics_row, "VIRTUAL WRITE", "0.0 MB/s", "Saves & installs", theme.ACCENT_PURPLE)
        self.write_card.pack(side="left", fill="both", expand=True, padx=6)

        self.cloud_card = self._metric_card(metrics_row, "CLOUD SYNC", "0.0 MB/s", "0 active transfers", theme.ACCENT_YELLOW)
        self.cloud_card.pack(side="left", fill="both", expand=True, padx=6)

        self.cache_card = self._metric_card(metrics_row, "SSD CACHE", "0.00 GB", "Limit: 50 GB (0%)", theme.ACCENT_GREEN, with_bar=True)
        self.cache_card.pack(side="left", fill="both", expand=True, padx=(6, 0))

    def _metric_card(
        self,
        parent,
        title: str,
        val: str,
        sub: str,
        color: str,
        with_bar: bool = False,
    ) -> ctk.CTkFrame:
        card = ctk.CTkFrame(
            parent,
            fg_color=theme.BG_CARD,
            corner_radius=12,
            border_width=1,
            border_color=theme.BORDER_COLOR,
        )
        ctk.CTkLabel(card, text=title, font=(theme.FONT_MAIN, 11, "bold"), text_color=theme.TEXT_MUTED).pack(anchor="w", padx=14, pady=(12, 2))
        val_lbl = ctk.CTkLabel(card, text=val, font=(theme.FONT_MAIN, 21, "bold"), text_color=color)
        val_lbl.pack(anchor="w", padx=14, pady=(0, 2))
        sub_lbl = ctk.CTkLabel(card, text=sub, font=(theme.FONT_MAIN, 11), text_color=theme.TEXT_MUTED)
        sub_lbl.pack(anchor="w", padx=14, pady=(0, 6 if with_bar else 12))
        if with_bar:
            bar = ctk.CTkProgressBar(card, fg_color=theme.BG_INPUT, progress_color=color, height=5)
            bar.set(0.0)
            bar.pack(fill="x", padx=14, pady=(0, 10))
            card.bar = bar
        card.val_lbl = val_lbl
        card.sub_lbl = sub_lbl
        return card

    def refresh_drives_list(self) -> None:
        drives = self.cfg.get_drives()
        keys = tuple(sorted(drives.keys()))
        if keys == self._rendered_keys and self._drive_widgets:
            return
        self._rendered_keys = keys
        self._drive_widgets.clear()
        self._last_drive_states.clear()

        for w in self.drives_scroll.winfo_children():
            w.destroy()

        if not drives:
            empty = ctk.CTkFrame(self.drives_scroll, fg_color="transparent")
            empty.pack(fill="both", expand=True, pady=36)
            ctk.CTkLabel(
                empty,
                text="No virtual drives configured yet.",
                font=(theme.FONT_MAIN, 15, "bold"),
                text_color=theme.TEXT_TITLE,
            ).pack()
            ctk.CTkLabel(
                empty,
                text="Click '+ Add Cloud Drive' to connect TeraBox, Google Drive, OneDrive, MEGA, or WebDAV.",
                font=(theme.FONT_MAIN, 12),
                text_color=theme.TEXT_MUTED,
            ).pack(pady=(4, 14))
            ctk.CTkButton(
                empty,
                text="Connect Cloud Account",
                fg_color=theme.ACCENT_PURPLE,
                hover_color=theme.ACCENT_PURPLE_HOVER,
                height=36,
                corner_radius=8,
                command=lambda: self.on_go_setup() if self.on_go_setup else None,
            ).pack()
            return

        for name, info in drives.items():
            provider = info.get("provider", "terabox")
            disp_name, _, badge = PROVIDERS.get(provider, (provider, "", "CL"))
            letter = str(info.get("drive_letter", "Z")).upper().rstrip(":")

            row = ctk.CTkFrame(
                self.drives_scroll,
                fg_color=theme.BG_INPUT,
                corner_radius=12,
                border_width=1,
                border_color=theme.BORDER_COLOR,
            )
            row.pack(fill="x", padx=8, pady=6)

            left = ctk.CTkFrame(row, fg_color="transparent")
            left.pack(side="left", fill="x", expand=True, padx=16, pady=12)

            title_line = ctk.CTkFrame(left, fg_color="transparent")
            title_line.pack(anchor="w")

            ctk.CTkLabel(
                title_line,
                text=f" {badge} ",
                font=(theme.FONT_MAIN, 11, "bold"),
                text_color=theme.BG_PRIMARY,
                fg_color=theme.ACCENT_CYAN,
                corner_radius=6,
            ).pack(side="left", padx=(0, 10))

            ctk.CTkLabel(
                title_line,
                text=f"{name}  ({letter}:\\)",
                font=(theme.FONT_MAIN, 14, "bold"),
                text_color=theme.TEXT_TITLE,
            ).pack(side="left", padx=(0, 10))

            status_lbl = ctk.CTkLabel(
                title_line,
                text="● OFFLINE",
                font=(theme.FONT_MAIN, 12, "bold"),
                text_color=theme.TEXT_MUTED,
            )
            status_lbl.pack(side="left")

            meta_lbl = ctk.CTkLabel(
                left,
                text=f"{disp_name}  •  Boot auto-mount: {'ON' if info.get('auto_mount', True) else 'OFF'}",
                font=(theme.FONT_MAIN, 11),
                text_color=theme.TEXT_MUTED,
            )
            meta_lbl.pack(anchor="w", pady=(4, 0))

            btns = ctk.CTkFrame(row, fg_color="transparent")
            btns.pack(side="right", padx=14, pady=12)

            open_btn = ctk.CTkButton(
                btns,
                text="Open",
                width=76,
                height=32,
                corner_radius=8,
                fg_color=theme.BG_HOVER,
                hover_color=theme.ACCENT_CYAN,
                text_color=theme.TEXT_TITLE,
                command=lambda l=letter: open_in_explorer(l),
            )
            open_btn.pack(side="left", padx=(0, 6))

            refresh_btn = ctk.CTkButton(
                btns,
                text="Sync",
                width=64,
                height=32,
                corner_radius=8,
                fg_color=theme.BG_HOVER,
                hover_color=theme.ACCENT_PURPLE,
                command=lambda n=name: threading.Thread(
                    target=lambda: self.mount_mgr.refresh_vfs_cache(n), daemon=True
                ).start(),
            )
            refresh_btn.pack(side="left", padx=(0, 6))

            toggle_btn = ctk.CTkButton(
                btns,
                text="Mount",
                width=94,
                height=32,
                corner_radius=8,
                fg_color=theme.ACCENT_PURPLE,
                hover_color=theme.ACCENT_PURPLE_HOVER,
                command=lambda n=name: self._toggle_mount(n),
            )
            toggle_btn.pack(side="left")

            self._drive_widgets[name] = {
                "status_lbl": status_lbl,
                "meta_lbl": meta_lbl,
                "toggle_btn": toggle_btn,
                "open_btn": open_btn,
                "provider": provider,
                "disp_name": disp_name,
                "info": info,
            }

            if provider == "terabox" and name not in self._quota_cache:
                threading.Thread(target=self._fetch_terabox_quota, args=(name,), daemon=True).start()

    def _fetch_terabox_quota(self, name: str) -> None:
        acct = self.cfg.get_terabox_account(name)
        if not acct or not acct.get("ndus"):
            return
        try:
            c = TeraBoxClient(acct["ndus"], acct.get("domain", "https://www.terabox.com"), acct.get("cookie_header", ""))
            c.init_session()
            self._quota_cache[name] = c.get_quota()
        except Exception:
            pass

    def _toggle_mount(self, name: str) -> None:
        st = self.mount_mgr.get_status(name)
        def worker():
            if st == MountStatus.MOUNTED:
                self.mount_mgr.unmount_drive(name)
            else:
                self.mount_mgr.mount_drive(name)
        threading.Thread(target=worker, daemon=True).start()

    def _mount_all(self) -> None:
        threading.Thread(target=self.mount_mgr.mount_all_auto, daemon=True).start()

    def _unmount_all(self) -> None:
        threading.Thread(target=self.mount_mgr.unmount_all, daemon=True).start()

    def _install_winfsp(self) -> None:
        self.btn_winfsp.configure(state="disabled", text="Installing…")
        def worker():
            ok, msg = install_winfsp_via_winget()
            self.after(0, lambda: self._on_winfsp_done(ok, msg))
        threading.Thread(target=worker, daemon=True).start()

    def _on_winfsp_done(self, ok: bool, msg: str) -> None:
        self._cached_winfsp_ok = is_winfsp_installed()
        self.btn_winfsp.configure(state="normal", text="Install WinFsp")
        if ok:
            self.btn_winfsp.pack_forget()
        self.env_badge.configure(text=f"● {msg}", text_color=theme.ACCENT_GREEN if ok else theme.ACCENT_RED)

    def _refresh_stats(self) -> None:
        try:
            if not self.winfo_viewable():
                self.after(2500, self._refresh_stats)
                return
        except Exception:
            pass

        self._env_tick += 1
        if self._cached_winfsp_ok is None or (not self._cached_winfsp_ok and self._env_tick % 10 == 0):
            self._cached_winfsp_ok = is_winfsp_installed()
        if not self._cached_rclone_ver and self.mount_mgr.rclone.is_installed:
            self._cached_rclone_ver = self.mount_mgr.rclone.get_version()

        winfsp_ok = bool(self._cached_winfsp_ok)
        rclone_ok = self.mount_mgr.rclone.is_installed
        if not winfsp_ok:
            env_txt = "● WinFsp Driver Missing (Required for virtual drives)"
            env_col = theme.ACCENT_YELLOW
            if not self.btn_winfsp.winfo_ismapped():
                self.btn_winfsp.pack(side="left", padx=(0, 8), before=self.btn_mount_all)
        else:
            if self.btn_winfsp.winfo_ismapped():
                self.btn_winfsp.pack_forget()
            r_txt = f"rclone {self._cached_rclone_ver}" if rclone_ok else "rclone auto-ready"
            env_txt = f"● WinFsp Ready  •  {r_txt}"
            env_col = theme.ACCENT_GREEN

        if env_txt != self._last_env_text:
            self._last_env_text = env_txt
            self.env_badge.configure(text=env_txt, text_color=env_col)

        self.refresh_drives_list()

        drives = self.cfg.get_drives()
        for name, w in self._drive_widgets.items():
            st = self.mount_mgr.get_status(name)
            err = self.mount_mgr.get_error(name)
            info = drives.get(name, w["info"])
            auto_str = "Boot auto-mount ON" if info.get("auto_mount", True) else "Manual mount"
            q = self._quota_cache.get(name)
            quota_str = f"  •  Storage: {_fmt_bytes(q['used'])} / {_fmt_bytes(q['total'])}" if q else ""

            state_sig = (st, err[:95] if err else "", auto_str, quota_str)
            if self._last_drive_states.get(name) == state_sig:
                continue
            self._last_drive_states[name] = state_sig

            if st == MountStatus.MOUNTED:
                w["status_lbl"].configure(text="● MOUNTED", text_color=theme.ACCENT_GREEN)
                w["toggle_btn"].configure(text="Unmount", fg_color=theme.ACCENT_RED, hover_color="#dc2626", state="normal")
                w["open_btn"].configure(state="normal")
                w["meta_lbl"].configure(text=f"{w['disp_name']}  •  {auto_str}{quota_str}")
            elif st == MountStatus.MOUNTING:
                w["status_lbl"].configure(text="● MOUNTING…", text_color=theme.ACCENT_YELLOW)
                w["toggle_btn"].configure(text="Mounting…", state="disabled")
                w["open_btn"].configure(state="disabled")
            elif st == MountStatus.ERROR:
                w["status_lbl"].configure(text="● ERROR", text_color=theme.ACCENT_RED)
                w["toggle_btn"].configure(text="Retry", fg_color=theme.ACCENT_PURPLE, hover_color=theme.ACCENT_PURPLE_HOVER, state="normal")
                w["open_btn"].configure(state="disabled")
                w["meta_lbl"].configure(text=f"Error: {err[:95]}" if err else "Mount failed")
            else:
                w["status_lbl"].configure(text="● OFFLINE", text_color=theme.TEXT_MUTED)
                w["toggle_btn"].configure(text="Mount", fg_color=theme.ACCENT_PURPLE, hover_color=theme.ACCENT_PURPLE_HOVER, state="normal")
                w["open_btn"].configure(state="disabled")
                w["meta_lbl"].configure(text=f"{w['disp_name']}  •  {auto_str}{quota_str}")

        stats = self.monitor.get_stats()
        max_gb = int(self.cfg.get("cache_size_gb", 50))
        used_gb = stats.cache_used_bytes / (1024**3)
        metric_sig = (
            round(stats.read_speed_mbps, 1),
            round(stats.write_speed_mbps, 1),
            round(stats.cloud_speed_mbps, 1),
            stats.active_transfers,
            round(used_gb, 2),
            max_gb,
            int(stats.cache_used_percent),
        )
        if metric_sig != self._last_metrics:
            self._last_metrics = metric_sig
            self.read_card.val_lbl.configure(text=f"{metric_sig[0]:.1f} MB/s")
            self.write_card.val_lbl.configure(text=f"{metric_sig[1]:.1f} MB/s")
            self.cloud_card.val_lbl.configure(text=f"{metric_sig[2]:.1f} MB/s")
            self.cloud_card.sub_lbl.configure(text=f"{metric_sig[3]} active cloud transfer(s)")
            self.cache_card.val_lbl.configure(text=f"{metric_sig[4]:.2f} GB")
            self.cache_card.sub_lbl.configure(text=f"Limit: {max_gb} GB ({metric_sig[6]}% used)")
            self.cache_card.bar.set(min(1.0, stats.cache_used_percent / 100.0))

        self.after(1200, self._refresh_stats)
