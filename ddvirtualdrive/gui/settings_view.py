"""Persistence, Windows Startup, Cache Tuning & System Diagnostics view."""

from __future__ import annotations

import os
import shutil
import threading
from tkinter import filedialog
import customtkinter as ctk

from ddvirtualdrive.core.config import Config
from ddvirtualdrive.core.drive_mount import DriveMountManager
from ddvirtualdrive.core.startup import (
    install_winfsp_via_winget,
    is_startup_enabled,
    is_winfsp_installed,
    set_startup_enabled,
)
from ddvirtualdrive.gui import theme


class SettingsView(ctk.CTkFrame):
    def __init__(
        self,
        master: ctk.CTkBaseClass,
        config: Config,
        mount_mgr: DriveMountManager,
        **kwargs,
    ) -> None:
        super().__init__(master, fg_color="transparent", **kwargs)
        self.cfg = config
        self.mount_mgr = mount_mgr
        self._build_ui()

    def _build_ui(self) -> None:
        head = ctk.CTkFrame(self, fg_color="transparent")
        head.pack(fill="x", padx=24, pady=(20, 8))

        ctk.CTkLabel(
            head,
            text="Persistence, Cache & System Settings",
            font=(theme.FONT_MAIN, 22, "bold"),
            text_color=theme.TEXT_TITLE,
        ).pack(anchor="w")

        ctk.CTkLabel(
            head,
            text="Keep your virtual drives persistent across Windows restarts and tune local SSD caching for apps.",
            font=(theme.FONT_MAIN, 13),
            text_color=theme.TEXT_MUTED,
        ).pack(anchor="w", pady=(2, 0))

        content = ctk.CTkScrollableFrame(self, fg_color="transparent")
        content.pack(fill="both", expand=True, padx=24, pady=8)

        # Card 1: Windows Persistence
        c1 = ctk.CTkFrame(content, fg_color=theme.BG_CARD, corner_radius=14, border_width=1, border_color=theme.BORDER_COLOR)
        c1.pack(fill="x", pady=(0, 12))

        ctk.CTkLabel(c1, text="Windows Restart Persistence", font=(theme.FONT_MAIN, 15, "bold"), text_color=theme.TEXT_TITLE).pack(anchor="w", padx=18, pady=(14, 6))

        self.var_startup = ctk.BooleanVar(value=is_startup_enabled() or bool(self.cfg.get("auto_start", True)))
        ctk.CTkCheckBox(
            c1,
            text="Start DDVirtualDrive automatically on Windows login & auto-mount drives",
            variable=self.var_startup,
            font=(theme.FONT_MAIN, 12),
            fg_color=theme.ACCENT_PURPLE,
        ).pack(anchor="w", padx=18, pady=(0, 8))

        self.var_tray = ctk.BooleanVar(value=bool(self.cfg.get("minimize_to_tray", True)))
        ctk.CTkCheckBox(
            c1,
            text="Minimize to System Tray when closing window (keeps drives mounted)",
            variable=self.var_tray,
            font=(theme.FONT_MAIN, 12),
            fg_color=theme.ACCENT_PURPLE,
        ).pack(anchor="w", padx=18, pady=(0, 14))

        # Card 2: SSD Cache
        c2 = ctk.CTkFrame(content, fg_color=theme.BG_CARD, corner_radius=14, border_width=1, border_color=theme.BORDER_COLOR)
        c2.pack(fill="x", pady=10)

        ctk.CTkLabel(c2, text="Local SSD Cache (Required for Installing & Running Apps)", font=(theme.FONT_MAIN, 15, "bold"), text_color=theme.TEXT_TITLE).pack(anchor="w", padx=18, pady=(14, 4))
        ctk.CTkLabel(c2, text="Active app files & chunks are buffered locally so Windows apps run at SSD speed.", font=(theme.FONT_MAIN, 12), text_color=theme.TEXT_MUTED).pack(anchor="w", padx=18, pady=(0, 10))

        dir_row = ctk.CTkFrame(c2, fg_color="transparent")
        dir_row.pack(fill="x", padx=18, pady=(0, 12))

        self.ent_cache_dir = ctk.CTkEntry(dir_row, fg_color=theme.BG_INPUT, border_color=theme.BORDER_COLOR, height=34)
        self.ent_cache_dir.insert(0, str(self.cfg.get_cache_dir()))
        self.ent_cache_dir.pack(side="left", fill="x", expand=True, padx=(0, 8))

        ctk.CTkButton(
            dir_row,
            text="Browse…",
            width=90,
            height=34,
            fg_color=theme.BG_HOVER,
            hover_color=theme.ACCENT_PURPLE,
            command=self._browse_dir,
        ).pack(side="right")

        curr_gb = int(self.cfg.get("cache_size_gb", 50))
        self.lbl_slider = ctk.CTkLabel(c2, text=f"Max Cache Size: {curr_gb} GB", font=(theme.FONT_MAIN, 12, "bold"), text_color=theme.TEXT_TITLE)
        self.lbl_slider.pack(anchor="w", padx=18, pady=(0, 2))

        self.slider_size = ctk.CTkSlider(
            c2,
            from_=10,
            to=250,
            number_of_steps=24,
            command=lambda v: self.lbl_slider.configure(text=f"Max Cache Size: {int(round(v))} GB"),
            progress_color=theme.ACCENT_PURPLE,
        )
        self.slider_size.set(curr_gb)
        self.slider_size.pack(fill="x", padx=18, pady=(0, 14))

        # Card 3: VFS Preset
        c3 = ctk.CTkFrame(content, fg_color=theme.BG_CARD, corner_radius=14, border_width=1, border_color=theme.BORDER_COLOR)
        c3.pack(fill="x", pady=10)

        ctk.CTkLabel(c3, text="VFS Streaming & App Preset", font=(theme.FONT_MAIN, 15, "bold"), text_color=theme.TEXT_TITLE).pack(anchor="w", padx=18, pady=(14, 6))
        self.preset_var = ctk.StringVar(value=self.cfg.get("preset", "balanced"))
        for mode, title in [
            ("performance", "ULTRA (128 MB Chunks, 512 MB Read-Ahead) — Best for large apps & games"),
            ("balanced", "BALANCED (64 MB Chunks, 256 MB Read-Ahead) — Recommended"),
            ("saver", "LOW DISK (32 MB Chunks, 128 MB Read-Ahead) — Minimal RAM/disk usage"),
        ]:
            ctk.CTkRadioButton(
                c3,
                text=title,
                value=mode,
                variable=self.preset_var,
                font=(theme.FONT_MAIN, 12),
                fg_color=theme.ACCENT_PURPLE,
            ).pack(anchor="w", padx=18, pady=4)
        ctk.CTkLabel(c3, text="", height=6).pack()

        # Card 4: Environment Tools
        c4 = ctk.CTkFrame(content, fg_color=theme.BG_CARD, corner_radius=14, border_width=1, border_color=theme.BORDER_COLOR)
        c4.pack(fill="x", pady=10)

        ctk.CTkLabel(c4, text="Driver & Engine Diagnostics", font=(theme.FONT_MAIN, 15, "bold"), text_color=theme.TEXT_TITLE).pack(anchor="w", padx=18, pady=(14, 6))
        diag_row = ctk.CTkFrame(c4, fg_color="transparent")
        diag_row.pack(fill="x", padx=18, pady=(0, 14))

        wf_txt = "WinFsp: Installed ✓" if is_winfsp_installed() else "WinFsp: Missing"
        self.lbl_wf = ctk.CTkLabel(diag_row, text=wf_txt, font=(theme.FONT_MAIN, 12), text_color=theme.ACCENT_GREEN if is_winfsp_installed() else theme.ACCENT_YELLOW)
        self.lbl_wf.pack(side="left", padx=(0, 16))

        ctk.CTkButton(
            diag_row,
            text="Install / Repair WinFsp",
            height=30,
            fg_color=theme.BG_HOVER,
            hover_color=theme.ACCENT_PURPLE,
            command=self._install_winfsp,
        ).pack(side="left", padx=(0, 10))

        ctk.CTkButton(
            diag_row,
            text="Open AppData Folder",
            height=30,
            fg_color=theme.BG_HOVER,
            hover_color=theme.ACCENT_CYAN,
            command=lambda: os.startfile(str(self.cfg.appdata_dir())),  # type: ignore[attr-defined]
        ).pack(side="left")

        # Bottom Action Row
        action_row = ctk.CTkFrame(self, fg_color="transparent")
        action_row.pack(fill="x", padx=24, pady=(8, 16))

        ctk.CTkButton(
            action_row,
            text="Save & Apply Settings",
            font=(theme.FONT_MAIN, 13, "bold"),
            fg_color=theme.ACCENT_PURPLE,
            hover_color="#6344e2",
            height=40,
            command=self._save_settings,
        ).pack(side="left", padx=(0, 10))

        ctk.CTkButton(
            action_row,
            text="Purge Local Cache",
            font=(theme.FONT_MAIN, 12),
            fg_color="transparent",
            border_width=1,
            border_color=theme.ACCENT_RED,
            text_color=theme.ACCENT_RED,
            hover_color=theme.BG_CARD,
            height=40,
            command=self._purge_cache,
        ).pack(side="left")

        self.lbl_status = ctk.CTkLabel(action_row, text="", font=(theme.FONT_MAIN, 12), text_color=theme.ACCENT_GREEN)
        self.lbl_status.pack(side="left", padx=16)

    def _browse_dir(self) -> None:
        path = filedialog.askdirectory(initialdir=self.ent_cache_dir.get())
        if path:
            self.ent_cache_dir.delete(0, "end")
            self.ent_cache_dir.insert(0, path)

    def _save_settings(self) -> None:
        auto_start = bool(self.var_startup.get())
        ok_st, msg_st = set_startup_enabled(auto_start)
        self.cfg.set("auto_start", auto_start)
        self.cfg.set("auto_mount_on_start", auto_start)
        self.cfg.set("minimize_to_tray", bool(self.var_tray.get()))
        self.cfg.set("cache_dir", self.ent_cache_dir.get().strip())
        self.cfg.set("cache_size_gb", int(round(self.slider_size.get())))

        preset = self.preset_var.get()
        self.cfg.set("preset", preset)
        if preset == "performance":
            self.cfg.set("chunk_size_mb", 128)
            self.cfg.set("read_ahead_mb", 512)
            self.cfg.set("buffer_size_mb", 256)
        elif preset == "saver":
            self.cfg.set("chunk_size_mb", 32)
            self.cfg.set("read_ahead_mb", 128)
            self.cfg.set("buffer_size_mb", 64)
        else:
            self.cfg.set("chunk_size_mb", 64)
            self.cfg.set("read_ahead_mb", 256)
            self.cfg.set("buffer_size_mb", 128)
        self.cfg.save()

        if ok_st:
            self.lbl_status.configure(text="Settings & Windows persistence saved ✓", text_color=theme.ACCENT_GREEN)
        else:
            self.lbl_status.configure(text=msg_st, text_color=theme.ACCENT_RED)
        self.after(4000, lambda: self.lbl_status.configure(text=""))

    def _purge_cache(self) -> None:
        cache_dir = self.cfg.get_cache_dir()
        def worker():
            try:
                if cache_dir.exists():
                    shutil.rmtree(cache_dir, ignore_errors=True)
                    cache_dir.mkdir(parents=True, exist_ok=True)
                self.after(0, lambda: self.lbl_status.configure(text="Cache cleared ✓", text_color=theme.ACCENT_GREEN))
            except Exception as exc:
                self.after(0, lambda: self.lbl_status.configure(text=f"Purge failed: {exc}", text_color=theme.ACCENT_RED))
        threading.Thread(target=worker, daemon=True).start()

    def _install_winfsp(self) -> None:
        self.lbl_status.configure(text="Installing WinFsp via winget…", text_color=theme.ACCENT_YELLOW)
        def worker():
            ok, msg = install_winfsp_via_winget()
            self.after(0, lambda: (
                self.lbl_wf.configure(text="WinFsp: Installed ✓" if is_winfsp_installed() else "WinFsp: Missing", text_color=theme.ACCENT_GREEN if ok else theme.ACCENT_RED),
                self.lbl_status.configure(text=msg, text_color=theme.ACCENT_GREEN if ok else theme.ACCENT_RED),
            ))
        threading.Thread(target=worker, daemon=True).start()
