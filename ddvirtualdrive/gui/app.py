"""Main application window & System Tray controller for DDVirtualDrive."""

from __future__ import annotations

import logging
import socket
import threading
import customtkinter as ctk
import pystray

from ddvirtualdrive import __app_name__, __version__
from ddvirtualdrive.core.config import Config
from ddvirtualdrive.core.drive_mount import DriveMountManager
from ddvirtualdrive.core.monitor import PerformanceMonitor
from ddvirtualdrive.core.rclone_manager import RcloneManager
from ddvirtualdrive.core.startup import open_in_explorer, set_startup_enabled
from ddvirtualdrive.gui import theme
from ddvirtualdrive.gui.cloud_setup import CloudSetupView
from ddvirtualdrive.gui.dashboard import DashboardView
from ddvirtualdrive.gui.settings_view import SettingsView

log = logging.getLogger(__name__)


class DDVirtualDriveApp(ctk.CTk):
    def __init__(self, minimized: bool = False, automount: bool = False) -> None:
        super().__init__()

        self.title(f"{__app_name__} v{__version__} — Cloud Virtual Drive")
        self.geometry("1100x710")
        self.minsize(960, 620)
        ctk.set_appearance_mode("dark")

        self.cfg = Config()
        self.cfg.load()
        self.rclone = RcloneManager(self.cfg)
        self.mount_mgr = DriveMountManager(self.cfg, self.rclone)
        self.monitor = PerformanceMonitor(self.cfg, self.mount_mgr)
        self.monitor.start()

        try:
            ico_path = theme.ensure_ico_file(self.cfg.appdata_dir() / "ddvirtualdrive.ico")
            self.iconbitmap(str(ico_path))
        except Exception:
            pass

        if self.cfg.get("auto_start", True):
            set_startup_enabled(True)

        self._tray_icon: pystray.Icon | None = None
        self._quitting = False
        self._active_tab = ""

        self._build_layout()
        self._select_tab("dashboard")
        self._start_tray()
        self._start_ipc_listener()
        self.mount_mgr.on_status_change(lambda _n, _s: self.after(0, self._update_sidebar_pill))

        self.protocol("WM_DELETE_WINDOW", self._on_window_close)

        if automount or (self.cfg.get("auto_mount_on_start", True) and self.cfg.get_drives()):
            threading.Thread(target=self.mount_mgr.mount_all_auto, daemon=True).start()

        if minimized:
            self.after(120, self.withdraw)

    def _build_layout(self) -> None:
        self.grid_columnconfigure(1, weight=1)
        self.grid_rowconfigure(0, weight=1)

        # Left Navigation Sidebar
        self.sidebar = ctk.CTkFrame(self, width=232, corner_radius=0, fg_color=theme.BG_SIDEBAR)
        self.sidebar.grid(row=0, column=0, sticky="nsew")
        self.sidebar.grid_propagate(False)

        brand = ctk.CTkFrame(self.sidebar, fg_color="transparent")
        brand.pack(fill="x", padx=20, pady=(24, 22))

        ctk.CTkLabel(
            brand,
            text="DDVirtualDrive",
            font=(theme.FONT_MAIN, 21, "bold"),
            text_color=theme.ACCENT_CYAN,
        ).pack(anchor="w")
        ctk.CTkLabel(
            brand,
            text=f"TeraBox & Cloud Disk v{__version__}",
            font=(theme.FONT_MAIN, 11),
            text_color=theme.TEXT_MUTED,
        ).pack(anchor="w", pady=(2, 0))

        self.nav_buttons: dict[str, ctk.CTkButton] = {}
        for tab_id, label in [
            ("dashboard", "Dashboard"),
            ("cloud_setup", "Cloud Accounts"),
            ("settings", "Persistence & Cache"),
        ]:
            btn = ctk.CTkButton(
                self.sidebar,
                text=f"  {label}",
                font=(theme.FONT_MAIN, 13, "bold"),
                anchor="w",
                height=42,
                corner_radius=10,
                fg_color="transparent",
                hover_color=theme.BG_HOVER,
                text_color=theme.TEXT_MUTED,
                command=lambda t=tab_id: self._select_tab(t),
            )
            btn.pack(fill="x", padx=14, pady=4)
            self.nav_buttons[tab_id] = btn

        # Sidebar bottom status + Quit
        bottom = ctk.CTkFrame(self.sidebar, fg_color="transparent")
        bottom.pack(side="bottom", fill="x", padx=16, pady=18)

        self.sidebar_pill = ctk.CTkLabel(
            bottom,
            text="● 0 Drives Active",
            font=(theme.FONT_MAIN, 11, "bold"),
            text_color=theme.TEXT_MUTED,
            fg_color=theme.BG_CARD,
            corner_radius=8,
            height=30,
        )
        self.sidebar_pill.pack(fill="x", pady=(0, 10))

        ctk.CTkButton(
            bottom,
            text="Quit & Unmount All",
            font=(theme.FONT_MAIN, 12, "bold"),
            fg_color="transparent",
            border_width=1,
            border_color=theme.BORDER_COLOR,
            text_color=theme.TEXT_MUTED,
            hover_color=theme.ACCENT_RED,
            height=36,
            corner_radius=8,
            command=self.quit_app,
        ).pack(fill="x", pady=(0, 8))

        ctk.CTkLabel(
            bottom,
            text="Engine: WinFsp + VFS Full",
            font=(theme.FONT_MAIN, 10),
            text_color=theme.TEXT_MUTED,
        ).pack(anchor="w")

        # Main Content Workspace (stacked grid cells for zero-flicker tkraise switching)
        self.main_container = ctk.CTkFrame(self, fg_color=theme.BG_PRIMARY, corner_radius=0)
        self.main_container.grid(row=0, column=1, sticky="nsew")
        self.main_container.grid_rowconfigure(0, weight=1)
        self.main_container.grid_columnconfigure(0, weight=1)

        self.dashboard_view = DashboardView(
            self.main_container,
            self.cfg,
            self.mount_mgr,
            self.monitor,
            on_go_setup=lambda: self._select_tab("cloud_setup"),
        )
        self.setup_view = CloudSetupView(
            self.main_container,
            self.cfg,
            self.rclone,
            self.mount_mgr,
            on_drives_changed=self._on_drives_changed,
        )
        self.settings_view = SettingsView(
            self.main_container,
            self.cfg,
            self.mount_mgr,
        )
        self.views = {
            "dashboard": self.dashboard_view,
            "cloud_setup": self.setup_view,
            "settings": self.settings_view,
        }
        for view in self.views.values():
            view.grid(row=0, column=0, sticky="nsew")

    def _update_sidebar_pill(self) -> None:
        count = len(self.mount_mgr.list_active_mounts())
        if count > 0:
            txt = f"● {count} Drive{'s' if count != 1 else ''} Mounted"
            col = theme.ACCENT_GREEN
        else:
            txt = "● No Active Mounts"
            col = theme.TEXT_MUTED
        self.sidebar_pill.configure(text=txt, text_color=col)

    def _on_drives_changed(self) -> None:
        self.dashboard_view.refresh_drives_list()
        self._update_sidebar_pill()
        if self.cfg.get("auto_start", True):
            set_startup_enabled(True)

    def _select_tab(self, tab_id: str) -> None:
        if self._active_tab == tab_id:
            return
        self._active_tab = tab_id
        self.views[tab_id].tkraise()
        if tab_id == "cloud_setup":
            self.setup_view.refresh_available_letters()

        for bid, btn in self.nav_buttons.items():
            if bid == tab_id:
                btn.configure(fg_color=theme.BG_HOVER, text_color=theme.TEXT_TITLE)
            else:
                btn.configure(fg_color="transparent", text_color=theme.TEXT_MUTED)

    # ── System Tray ─────────────────────────────────────────────────────
    def _build_tray_menu(self) -> pystray.Menu:
        items = [
            pystray.MenuItem("Open DDVirtualDrive", lambda: self.after(0, self.show_window), default=True),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem(
                "Mount All Drives",
                lambda: threading.Thread(target=self.mount_mgr.mount_all_auto, daemon=True).start(),
            ),
            pystray.MenuItem(
                "Unmount All Drives",
                lambda: threading.Thread(target=self.mount_mgr.unmount_all, daemon=True).start(),
            ),
        ]
        active = self.mount_mgr.list_active_mounts()
        if active:
            items.append(pystray.Menu.SEPARATOR)
            for m in active:
                items.append(
                    pystray.MenuItem(
                        f"Open {m.name} ({m.drive_letter}:\\)",
                        lambda _icon=None, _item=None, l=m.drive_letter: open_in_explorer(l),
                    )
                )
        items.extend(
            [
                pystray.Menu.SEPARATOR,
                pystray.MenuItem("Quit & Unmount All", lambda: self.after(0, self.quit_app)),
            ]
        )
        return pystray.Menu(*items)

    def _start_tray(self) -> None:
        try:
            img = theme.create_tray_image(active=True, size=64)
            self._tray_icon = pystray.Icon(
                "DDVirtualDrive",
                img,
                "DDVirtualDrive",
                menu=self._build_tray_menu(),
            )
            self.mount_mgr.on_status_change(lambda _n, _s: self._refresh_tray_menu())
            threading.Thread(target=self._tray_icon.run, daemon=True, name="ddvd-tray").start()
        except Exception as exc:
            log.warning("Tray icon failed to start: %s", exc)

    def _refresh_tray_menu(self) -> None:
        if self._tray_icon is not None:
            try:
                self._tray_icon.menu = self._build_tray_menu()
                self._tray_icon.update_menu()
            except Exception:
                pass

    def show_window(self) -> None:
        self.deiconify()
        self.lift()
        self.focus_force()

    def _on_window_close(self) -> None:
        if self.cfg.get("minimize_to_tray", True) and self._tray_icon is not None:
            self.withdraw()
            return
        self.quit_app()

    # ── Single-instance IPC Wakeup ──────────────────────────────────────
    def _start_ipc_listener(self) -> None:
        port_file = self.cfg.appdata_dir() / "ipc.port"

        def server_loop():
            try:
                srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                srv.bind(("127.0.0.1", 0))
                srv.listen(4)
                port = srv.getsockname()[1]
                port_file.write_text(str(port), encoding="utf-8")
                while not self._quitting:
                    srv.settimeout(1.0)
                    try:
                        conn, _ = srv.accept()
                    except socket.timeout:
                        continue
                    with conn:
                        data = conn.recv(64).decode("utf-8", errors="ignore").strip()
                        if data == "SHOW":
                            self.after(0, self.show_window)
                srv.close()
            except Exception as exc:
                log.debug("IPC listener stopped: %s", exc)

        threading.Thread(target=server_loop, daemon=True, name="ddvd-ipc").start()

    def quit_app(self) -> None:
        self._quitting = True
        try:
            self.mount_mgr.unmount_all()
        except Exception:
            pass
        try:
            self.monitor.stop()
        except Exception:
            pass
        if self._tray_icon is not None:
            try:
                self._tray_icon.stop()
            except Exception:
                pass
        try:
            port_file = self.cfg.appdata_dir() / "ipc.port"
            if port_file.exists():
                port_file.unlink()
        except Exception:
            pass
        self.destroy()
