"""Cloud connection setup view — TeraBox browser login/cookie + Google Drive, OneDrive & more."""

from __future__ import annotations

import threading
import customtkinter as ctk

from ddvirtualdrive.core.config import Config
from ddvirtualdrive.core.drive_mount import DriveMountManager
from ddvirtualdrive.core.rclone_manager import PROVIDERS, RcloneManager
from ddvirtualdrive.core.terabox_auth import (
    login_terabox_via_browser,
    parse_cookie_input,
    verify_terabox_credentials,
)
from ddvirtualdrive.gui import theme


class CloudSetupView(ctk.CTkFrame):
    def __init__(
        self,
        master: ctk.CTkBaseClass,
        config: Config,
        rclone: RcloneManager,
        mount_mgr: DriveMountManager,
        on_drives_changed=None,
        **kwargs,
    ) -> None:
        super().__init__(master, fg_color="transparent", **kwargs)
        self.cfg = config
        self.rclone = rclone
        self.mount_mgr = mount_mgr
        self.on_drives_changed = on_drives_changed
        self._selected_provider = "terabox"
        self.dyn_entries: dict[str, ctk.CTkEntry] = {}

        self._build_ui()
        self._refresh_drives_list()

    def _build_ui(self) -> None:
        head = ctk.CTkFrame(self, fg_color="transparent")
        head.pack(fill="x", padx=24, pady=(20, 10))

        ctk.CTkLabel(
            head,
            text="Connect Cloud Accounts",
            font=(theme.FONT_MAIN, 22, "bold"),
            text_color=theme.TEXT_TITLE,
        ).pack(anchor="w")

        ctk.CTkLabel(
            head,
            text="Connect TeraBox, Google Drive, OneDrive, Dropbox, MEGA, S3, or WebDAV as persistent Windows drives.",
            font=(theme.FONT_MAIN, 13),
            text_color=theme.TEXT_MUTED,
        ).pack(anchor="w", pady=(2, 0))

        split = ctk.CTkFrame(self, fg_color="transparent")
        split.pack(fill="both", expand=True, padx=24, pady=8)

        # Left: Add Drive Form
        form_card = ctk.CTkScrollableFrame(
            split,
            fg_color=theme.BG_CARD,
            corner_radius=14,
            border_width=1,
            border_color=theme.BORDER_COLOR,
        )
        form_card.pack(side="left", fill="both", expand=True, padx=(0, 10))

        ctk.CTkLabel(
            form_card,
            text="Add New Virtual Drive",
            font=(theme.FONT_MAIN, 16, "bold"),
            text_color=theme.TEXT_TITLE,
        ).pack(anchor="w", padx=18, pady=(14, 10))

        # Provider selector
        ctk.CTkLabel(form_card, text="Cloud Provider", font=(theme.FONT_MAIN, 12), text_color=theme.TEXT_MUTED).pack(anchor="w", padx=18, pady=(0, 4))
        prov_labels = [f"[{badge}]  {name}" for _, (name, _, badge) in PROVIDERS.items()]
        self.prov_dropdown = ctk.CTkOptionMenu(
            form_card,
            values=prov_labels,
            fg_color=theme.BG_INPUT,
            button_color=theme.BG_HOVER,
            command=self._on_provider_change,
            height=36,
        )
        self.prov_dropdown.set(prov_labels[0])
        self.prov_dropdown.pack(fill="x", padx=18, pady=(0, 10))

        # Drive Name + Letter row
        row1 = ctk.CTkFrame(form_card, fg_color="transparent")
        row1.pack(fill="x", padx=18, pady=(0, 10))

        left_name = ctk.CTkFrame(row1, fg_color="transparent")
        left_name.pack(side="left", fill="x", expand=True, padx=(0, 10))
        ctk.CTkLabel(left_name, text="Drive Name (no spaces)", font=(theme.FONT_MAIN, 12), text_color=theme.TEXT_MUTED).pack(anchor="w", pady=(0, 4))
        self.ent_name = ctk.CTkEntry(left_name, fg_color=theme.BG_INPUT, border_color=theme.BORDER_COLOR, height=34)
        self.ent_name.insert(0, "TeraBox")
        self.ent_name.pack(fill="x")

        right_letter = ctk.CTkFrame(row1, fg_color="transparent")
        right_letter.pack(side="right")
        ctk.CTkLabel(right_letter, text="Drive Letter", font=(theme.FONT_MAIN, 12), text_color=theme.TEXT_MUTED).pack(anchor="w", pady=(0, 4))
        avail = self.cfg.get_available_drive_letters()
        default_letter = "Z" if "Z" in avail else (avail[-1] if avail else "Z")
        self.opt_letter = ctk.CTkOptionMenu(
            right_letter,
            values=[f"{l}:" for l in avail] or ["Z:"],
            fg_color=theme.BG_INPUT,
            button_color=theme.BG_HOVER,
            width=95,
            height=34,
        )
        self.opt_letter.set(f"{default_letter}:")
        self.opt_letter.pack()

        # Auto-mount checkbox
        self.var_automount = ctk.BooleanVar(value=True)
        ctk.CTkCheckBox(
            form_card,
            text="Auto-mount this drive on Windows startup",
            variable=self.var_automount,
            font=(theme.FONT_MAIN, 12),
            fg_color=theme.ACCENT_PURPLE,
        ).pack(anchor="w", padx=18, pady=(2, 10))

        # Dynamic provider fields
        self.fields_frame = ctk.CTkFrame(form_card, fg_color="transparent")
        self.fields_frame.pack(fill="x", padx=18, pady=(0, 10))
        self._render_provider_fields("terabox")

        # Action submit button (for non-browser-login flows or cookie submit)
        self.btn_submit = ctk.CTkButton(
            form_card,
            text="Connect & Mount Drive",
            font=(theme.FONT_MAIN, 13, "bold"),
            fg_color=theme.ACCENT_PURPLE,
            hover_color="#6344e2",
            height=40,
            command=self._on_submit,
        )
        self.btn_submit.pack(fill="x", padx=18, pady=(4, 8))

        self.lbl_feedback = ctk.CTkLabel(
            form_card,
            text="",
            font=(theme.FONT_MAIN, 12),
            text_color=theme.ACCENT_GREEN,
            wraplength=420,
            justify="left",
        )
        self.lbl_feedback.pack(anchor="w", padx=18, pady=(0, 14))

        # Right: Saved Drives List
        list_card = ctk.CTkFrame(
            split,
            fg_color=theme.BG_CARD,
            corner_radius=14,
            border_width=1,
            border_color=theme.BORDER_COLOR,
            width=330,
        )
        list_card.pack(side="right", fill="both", padx=(10, 0))
        list_card.pack_propagate(False)

        ctk.CTkLabel(
            list_card,
            text="Configured Drives",
            font=(theme.FONT_MAIN, 15, "bold"),
            text_color=theme.TEXT_TITLE,
        ).pack(anchor="w", padx=18, pady=(14, 10))

        self.drives_scroll = ctk.CTkScrollableFrame(list_card, fg_color="transparent")
        self.drives_scroll.pack(fill="both", expand=True, padx=10, pady=(0, 12))

    def refresh_available_letters(self) -> None:
        avail = self.cfg.get_available_drive_letters()
        values = [f"{l}:" for l in avail] or ["Z:"]
        self.opt_letter.configure(values=values)
        current = self.opt_letter.get()
        if current not in values:
            default_letter = "Z:" if "Z:" in values else values[-1]
            self.opt_letter.set(default_letter)

    def _on_provider_change(self, choice: str) -> None:
        for key, (name, _, _) in PROVIDERS.items():
            if name in choice:
                self._selected_provider = key
                default_names = {
                    "terabox": "TeraBox",
                    "gdrive": "GoogleDrive",
                    "onedrive": "OneDrive",
                    "dropbox": "Dropbox",
                    "mega": "MEGA",
                    "webdav": "WebDAV",
                    "s3": "AmazonS3",
                    "b2": "BackblazeB2",
                }
                self.ent_name.delete(0, "end")
                self.ent_name.insert(0, default_names.get(key, "CloudDrive"))
                self._render_provider_fields(key)
                break

    def _render_provider_fields(self, key: str) -> None:
        for w in self.fields_frame.winfo_children():
            w.destroy()
        self.dyn_entries.clear()

        if key == "terabox":
            self.btn_browser_login = ctk.CTkButton(
                self.fields_frame,
                text="Sign in with TeraBox Browser (Recommended)",
                font=(theme.FONT_MAIN, 13, "bold"),
                fg_color=theme.ACCENT_CYAN,
                text_color="#0b0d14",
                hover_color="#22d3ee",
                height=38,
                command=self._on_terabox_browser_login,
            )
            self.btn_browser_login.pack(fill="x", pady=(4, 10))

            ctk.CTkLabel(
                self.fields_frame,
                text="— OR paste your TeraBox 'ndus' cookie directly —",
                font=(theme.FONT_MAIN, 11),
                text_color=theme.TEXT_MUTED,
            ).pack(anchor="center", pady=(0, 6))

            ctk.CTkLabel(
                self.fields_frame,
                text="TeraBox ndus cookie (or full Cookie header):",
                font=(theme.FONT_MAIN, 11),
                text_color=theme.TEXT_MUTED,
            ).pack(anchor="w", pady=(2, 3))
            ent = ctk.CTkEntry(
                self.fields_frame,
                placeholder_text="Paste ndus=... value from terabox.com",
                fg_color=theme.BG_INPUT,
                border_color=theme.BORDER_COLOR,
                height=34,
            )
            ent.pack(fill="x", pady=(0, 6))
            self.dyn_entries["cookie"] = ent

            ctk.CTkLabel(
                self.fields_frame,
                text="Domain (auto-detected, usually https://www.terabox.com):",
                font=(theme.FONT_MAIN, 11),
                text_color=theme.TEXT_MUTED,
            ).pack(anchor="w", pady=(2, 3))
            dom = ctk.CTkEntry(
                self.fields_frame,
                fg_color=theme.BG_INPUT,
                border_color=theme.BORDER_COLOR,
                height=32,
            )
            dom.insert(0, "https://www.terabox.com")
            dom.pack(fill="x")
            self.dyn_entries["domain"] = dom

        elif key == "gdrive":
            ctk.CTkLabel(
                self.fields_frame,
                text="Uses browser OAuth. Optional: paste your own Google Cloud OAuth Client ID & Secret below to avoid rclone's shared '403 rate_limit_exceeded' error.",
                font=(theme.FONT_MAIN, 12),
                text_color=theme.TEXT_MUTED,
                wraplength=400,
                justify="left",
            ).pack(anchor="w", pady=(6, 6))
            self._add_field("client_id", "Google Client ID (optional):")
            self._add_field("client_secret", "Google Client Secret (optional):", secret=True)

        elif key in ("onedrive", "dropbox"):
            ctk.CTkLabel(
                self.fields_frame,
                text="Clicking 'Connect & Mount Drive' will open your browser to sign in securely via official OAuth.",
                font=(theme.FONT_MAIN, 12),
                text_color=theme.TEXT_MUTED,
                wraplength=400,
                justify="left",
            ).pack(anchor="w", pady=6)

        elif key == "mega":
            self._add_field("user", "MEGA Email:")
            self._add_field("pass", "MEGA Password:", secret=True)

        elif key == "webdav":
            self._add_field("url", "WebDAV Server URL (https://...):")
            self._add_field("user", "Username:")
            self._add_field("pass", "Password / App Token:", secret=True)

        elif key == "s3":
            self._add_field("provider", "S3 Provider (AWS, Cloudflare, Minio, Other):", default="AWS")
            self._add_field("access_key_id", "Access Key ID:")
            self._add_field("secret_access_key", "Secret Access Key:", secret=True)
            self._add_field("endpoint", "Endpoint URL (optional for AWS):")
            self._add_field("region", "Region (e.g. us-east-1):")

        elif key == "b2":
            self._add_field("account", "Account ID / Key ID:")
            self._add_field("key", "Application Key:", secret=True)

    def _add_field(self, fid: str, label: str, secret: bool = False, default: str = "") -> None:
        ctk.CTkLabel(self.fields_frame, text=label, font=(theme.FONT_MAIN, 11), text_color=theme.TEXT_MUTED).pack(anchor="w", pady=(4, 2))
        e = ctk.CTkEntry(
            self.fields_frame,
            fg_color=theme.BG_INPUT,
            border_color=theme.BORDER_COLOR,
            height=32,
            show="*" if secret else "",
        )
        if default:
            e.insert(0, default)
        e.pack(fill="x", pady=(0, 4))
        self.dyn_entries[fid] = e

    def _clean_drive_inputs(self) -> tuple[str, str, bool] | None:
        raw_name = self.ent_name.get().strip().replace(" ", "_")
        name = "".join(ch for ch in raw_name if ch.isalnum() or ch in ("_", "-"))
        if not name:
            self._set_feedback("Please enter a valid Drive Name (letters/numbers).", error=True)
            return None
        letter = self.opt_letter.get().replace(":", "").strip().upper()
        auto_mount = bool(self.var_automount.get())
        return name, letter, auto_mount

    def _set_feedback(self, msg: str, error: bool = False, pending: bool = False) -> None:
        color = theme.ACCENT_RED if error else (theme.ACCENT_YELLOW if pending else theme.ACCENT_GREEN)
        self.lbl_feedback.configure(text=msg, text_color=color)

    def _on_terabox_browser_login(self) -> None:
        parsed = self._clean_drive_inputs()
        if not parsed:
            return
        name, letter, auto_mount = parsed
        self.btn_submit.configure(state="disabled")
        if hasattr(self, "btn_browser_login"):
            self.btn_browser_login.configure(state="disabled")
        self._set_feedback("Opening TeraBox browser sign-in window…", pending=True)

        def worker():
            try:
                res = login_terabox_via_browser(
                    status_cb=lambda m: self.after(0, lambda msg=m: self._set_feedback(msg, pending=True))
                )
                self.cfg.save_terabox_account(
                    name,
                    ndus=res["ndus"],
                    domain=res["domain"],
                    cookie_header=res["cookie_header"],
                )
                self.cfg.set_drive(
                    name,
                    {
                        "provider": "terabox",
                        "drive_letter": letter,
                        "auto_mount": auto_mount,
                        "volname": f"TeraBox ({letter})",
                    },
                )
                self.after(0, lambda: self._set_feedback(f"TeraBox connected! Mounting {letter}:\\…", pending=True))
                ok, msg = self.mount_mgr.mount_drive(name)
                self.after(0, lambda: self._finish_connect(ok, msg))
            except Exception as exc:
                self.after(0, lambda e=str(exc): self._finish_connect(False, e))

        threading.Thread(target=worker, daemon=True).start()

    def _on_submit(self) -> None:
        parsed = self._clean_drive_inputs()
        if not parsed:
            return
        name, letter, auto_mount = parsed
        prov = self._selected_provider

        vals = {k: e.get().strip() for k, e in self.dyn_entries.items()}
        self.btn_submit.configure(state="disabled")
        self._set_feedback("Configuring cloud drive…", pending=True)

        def worker():
            try:
                if prov == "terabox":
                    raw_cookie = vals.get("cookie", "")
                    ndus, full_cookie = parse_cookie_input(raw_cookie)
                    if not ndus:
                        self.after(0, lambda: self._finish_connect(False, "Please click 'Sign in with TeraBox Browser' or paste a valid ndus cookie."))
                        return
                    dom = vals.get("domain") or "https://www.terabox.com"
                    info = verify_terabox_credentials(ndus, dom, full_cookie)
                    self.cfg.save_terabox_account(
                        name,
                        ndus=ndus,
                        domain=info.get("domain", dom),
                        cookie_header=full_cookie,
                    )
                    self.cfg.set_drive(
                        name,
                        {
                            "provider": "terabox",
                            "drive_letter": letter,
                            "auto_mount": auto_mount,
                            "volname": f"TeraBox ({letter})",
                        },
                    )
                    ok, msg = self.mount_mgr.mount_drive(name)
                    self.after(0, lambda: self._finish_connect(ok, msg))
                    return

                if prov in ("gdrive", "onedrive", "dropbox"):
                    self.after(0, lambda: self._set_feedback("Complete sign-in in the browser window that opens…", pending=True))
                    extra = {k: v for k, v in vals.items() if v} if prov == "gdrive" else None
                    ok, msg = self.rclone.add_oauth_remote(name, prov, extra_params=extra)
                    if not ok:
                        self.after(0, lambda: self._finish_connect(False, msg))
                        return
                else:
                    _, rclone_type, _ = PROVIDERS[prov]
                    if prov == "webdav":
                        vals.setdefault("vendor", "other")
                    ok, msg = self.rclone.upsert_remote(name, rclone_type, vals)
                    if not ok:
                        self.after(0, lambda: self._finish_connect(False, msg))
                        return

                self.cfg.set_drive(
                    name,
                    {
                        "provider": prov,
                        "drive_letter": letter,
                        "auto_mount": auto_mount,
                        "volname": f"{PROVIDERS[prov][0]} ({letter})",
                    },
                )
                ok_m, msg_m = self.mount_mgr.mount_drive(name)
                self.after(0, lambda: self._finish_connect(ok_m, msg_m))
            except Exception as exc:
                self.after(0, lambda e=str(exc): self._finish_connect(False, e))

        threading.Thread(target=worker, daemon=True).start()

    def _finish_connect(self, ok: bool, msg: str) -> None:
        self.btn_submit.configure(state="normal")
        if hasattr(self, "btn_browser_login") and self.btn_browser_login.winfo_exists():
            self.btn_browser_login.configure(state="normal")
        self._set_feedback(msg, error=not ok)
        self._refresh_drives_list()
        if self.on_drives_changed:
            self.on_drives_changed()

    def _refresh_drives_list(self) -> None:
        for w in self.drives_scroll.winfo_children():
            w.destroy()

        drives = self.cfg.get_drives()
        if not drives:
            ctk.CTkLabel(
                self.drives_scroll,
                text="No drives configured yet.\nConnect TeraBox or another cloud on the left.",
                font=(theme.FONT_MAIN, 12),
                text_color=theme.TEXT_MUTED,
                justify="center",
            ).pack(pady=40)
            return

        for name, info in drives.items():
            prov = info.get("provider", "terabox")
            disp, _, badge = PROVIDERS.get(prov, (prov, "", "CL"))
            letter = str(info.get("drive_letter", "Z")).upper()

            card = ctk.CTkFrame(self.drives_scroll, fg_color=theme.BG_INPUT, corner_radius=8)
            card.pack(fill="x", pady=4)

            ctk.CTkLabel(
                card,
                text=f"[{badge}] {name}  →  {letter}:\\",
                font=(theme.FONT_MAIN, 13, "bold"),
                text_color=theme.TEXT_TITLE,
            ).pack(anchor="w", padx=10, pady=(8, 2))

            ctk.CTkLabel(
                card,
                text=f"{disp}  •  Boot auto-mount: {'ON' if info.get('auto_mount', True) else 'OFF'}",
                font=(theme.FONT_MAIN, 11),
                text_color=theme.TEXT_MUTED,
            ).pack(anchor="w", padx=10, pady=(0, 6))

            btn_row = ctk.CTkFrame(card, fg_color="transparent")
            btn_row.pack(fill="x", padx=10, pady=(0, 8))

            ctk.CTkButton(
                btn_row,
                text="Toggle Boot",
                font=(theme.FONT_MAIN, 11),
                height=26,
                width=85,
                fg_color=theme.BG_HOVER,
                hover_color=theme.ACCENT_PURPLE,
                command=lambda n=name: self._toggle_auto_mount(n),
            ).pack(side="left")

            ctk.CTkButton(
                btn_row,
                text="Remove",
                font=(theme.FONT_MAIN, 11),
                height=26,
                width=70,
                fg_color="transparent",
                hover_color=theme.ACCENT_RED,
                text_color=theme.ACCENT_RED,
                command=lambda n=name: self._remove_drive(n),
            ).pack(side="right")

    def _toggle_auto_mount(self, name: str) -> None:
        drives = self.cfg.get_drives()
        if name in drives:
            info = dict(drives[name])
            info["auto_mount"] = not info.get("auto_mount", True)
            self.cfg.set_drive(name, info)
            self._refresh_drives_list()
            if self.on_drives_changed:
                self.on_drives_changed()

    def _remove_drive(self, name: str) -> None:
        def worker():
            self.mount_mgr.unmount_drive(name)
            self.rclone.remove_remote(name)
            self.cfg.remove_drive(name)
            self.after(0, self._refresh_drives_list)
            if self.on_drives_changed:
                self.after(0, self.on_drives_changed)
        threading.Thread(target=worker, daemon=True).start()
