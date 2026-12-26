"""
MyPC Remote — Windows Liquid Glass Dashboard
Developed by PRxVoidBorn

Key guarantees:
- Native Windows 11 DWM title-bar color matching Light / Dark / AMOLED
- Single top-right Settings button opening in-place (NO extra Settings tab)
- Window dimensions never resize when toggling Settings
- Default appearance: AMOLED + Green (balanced emerald)
- LAN-only hosting with single-use 2-minute QR pairing codes
- Clean --smoke mode for offline automated verification
"""

from __future__ import annotations

import argparse
import asyncio
import ctypes
import os
import queue
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from typing import Any

from PIL import Image, ImageDraw, ImageTk

from host import APP_AUTHOR, APP_NAME, DEFAULT_PORT, PROTOCOL_VERSION, WINDOWS_VERSION
from host.config import (
    ACCENT_COLORS,
    APPEARANCE_MODES,
    SettingsStore,
    discover_private_interfaces,
    resolve_theme,
)
from host.monitor import SystemMonitor
from host.security import build_pairing_payload, render_qr_image
from host.server import RemoteHostServer

WINDOW_WIDTH = 760
WINDOW_HEIGHT = 600


def _hex_to_colorref(hex_color: str) -> int:
    clean = hex_color.lstrip("#")
    r = int(clean[0:2], 16)
    g = int(clean[2:4], 16)
    b = int(clean[4:6], 16)
    return (b << 16) | (g << 8) | r


def apply_dwm_titlebar(window: tk.Misc, theme: dict[str, Any]) -> bool:
    """Match native Windows 11 title bar & caption text to the active theme."""
    if sys.platform != "win32":
        return False
    try:
        window.update_idletasks()
        hwnd = ctypes.windll.user32.GetParent(window.winfo_id()) or window.winfo_id()
        dwmapi = ctypes.windll.dwmapi
        dark = ctypes.c_int(1 if theme["immersive_dark"] else 0)
        cap_bg = ctypes.c_int(_hex_to_colorref(theme["titlebar_bg"]))
        cap_fg = ctypes.c_int(_hex_to_colorref(theme["titlebar_text"]))
        border = ctypes.c_int(_hex_to_colorref(theme["border"]))
        # DWMWA_USE_IMMERSIVE_DARK_MODE = 20, BORDER_COLOR = 34, CAPTION_COLOR = 35, TEXT_COLOR = 36
        dwmapi.DwmSetWindowAttribute(hwnd, 20, ctypes.byref(dark), 4)
        dwmapi.DwmSetWindowAttribute(hwnd, 34, ctypes.byref(border), 4)
        dwmapi.DwmSetWindowAttribute(hwnd, 35, ctypes.byref(cap_bg), 4)
        dwmapi.DwmSetWindowAttribute(hwnd, 36, ctypes.byref(cap_fg), 4)
        return True
    except Exception:
        return False


class MyPCRemoteApp:
    def __init__(self, data_dir: Path | None = None, smoke: bool = False) -> None:
        self.smoke = smoke
        self.store = SettingsStore(data_dir)
        self.theme = resolve_theme(self.store.get("appearance_mode", "AMOLED"), self.store.get("accent_color", "Green"))
        self.monitor = SystemMonitor(cache_seconds=1.5)
        self.interfaces = discover_private_interfaces() if not smoke else [{"interface": "Ethernet (mock)", "ip": "192.168.1.10", "netmask": "255.255.255.0", "cidr": "192.168.1.0/24"}]

        self.server: RemoteHostServer | None = None
        self.loop: asyncio.AbstractEventLoop | None = None
        self.loop_thread: threading.Thread | None = None
        self._event_queue: queue.SimpleQueue[tuple[str, Any]] = queue.SimpleQueue()
        self._qr_photo: ImageTk.PhotoImage | None = None
        self._starting = False
        self._tray_icon: Any = None
        self._quitting = False

        self.active_tab = "Home"
        self.in_settings = False
        self._last_tab = "Home"

        self.root = tk.Tk()
        self.root.title(APP_NAME)
        self.root.geometry(f"{WINDOW_WIDTH}x{WINDOW_HEIGHT}")
        self.root.minsize(WINDOW_WIDTH, WINDOW_HEIGHT)
        self.root.maxsize(WINDOW_WIDTH, WINDOW_HEIGHT)
        self.root.resizable(False, False)
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

        self._build_layout()
        self.apply_theme()
        self._show_tab("Home")

        if not self.smoke:
            self._init_tray()
            self.root.after(250, self._tick)
            if bool(self.store.get("auto_start_hosting", False)):
                self.root.after(450, self._start_server)

    # ------------------------------------------------------------------
    # Layout Construction (Fixed geometry — Settings swaps in place!)
    # ------------------------------------------------------------------

    def _build_layout(self) -> None:
        self.header = tk.Frame(self.root, height=52, padx=16)
        self.header.pack(fill="x", side="top")
        self.header.pack_propagate(False)

        self.brand_label = tk.Label(self.header, text=APP_NAME, font=("Segoe UI", 14, "bold"))
        self.brand_label.pack(side="left", pady=10)

        self.status_badge = tk.Label(self.header, text="● Stopped", font=("Segoe UI", 9, "bold"), padx=8, pady=2)
        self.status_badge.pack(side="left", padx=12)

        self.settings_btn = tk.Button(
            self.header,
            text="Settings",
            font=("Segoe UI", 9, "bold"),
            relief="flat",
            bd=0,
            padx=12,
            pady=5,
            cursor="hand2",
            command=self.toggle_settings,
        )
        self.settings_btn.pack(side="right")

        # Navigation bar (only Home, Devices, Files — NEVER Settings!)
        self.nav_bar = tk.Frame(self.root, height=40, padx=16)
        self.nav_bar.pack(fill="x", side="top")
        self.nav_bar.pack_propagate(False)
        self.nav_buttons: dict[str, tk.Button] = {}
        for tab in ("Home", "Devices", "Files"):
            btn = tk.Button(
                self.nav_bar,
                text=tab,
                font=("Segoe UI", 9, "bold"),
                relief="flat",
                bd=0,
                padx=14,
                pady=5,
                cursor="hand2",
                command=lambda t=tab: self._show_tab(t),
            )
            btn.pack(side="left", padx=(0, 6), pady=4)
            self.nav_buttons[tab] = btn

        # Fixed main container where tabs AND Settings swap in place
        self.body = tk.Frame(self.root, padx=16, pady=12)
        self.body.pack(fill="both", expand=True)

        self.pages: dict[str, tk.Frame] = {
            "Home": self._build_home_page(),
            "Devices": self._build_devices_page(),
            "Files": self._build_files_page(),
            "Settings": self._build_settings_page(),
        }

        self.footer = tk.Frame(self.root, height=28, padx=16)
        self.footer.pack(fill="x", side="bottom")
        self.footer.pack_propagate(False)
        self.footer_lbl = tk.Label(
            self.footer,
            text=f"{APP_NAME} {WINDOWS_VERSION}",
            font=("Segoe UI", 8),
        )
        self.footer_lbl.pack(side="left", pady=4)

    def _build_home_page(self) -> tk.Frame:
        page = tk.Frame(self.body)

        # Left column: Host controls + live stats
        left = tk.Frame(page)
        left.pack(side="left", fill="both", expand=True, padx=(0, 10))

        self.host_card = tk.Frame(left, padx=14, pady=12, highlightthickness=1)
        self.host_card.pack(fill="x")
        tk.Label(self.host_card, text="Local Network Hosting", font=("Segoe UI", 10, "bold"), anchor="w").pack(fill="x")

        ip_values = [f"{i['ip']} ({i['interface']})" for i in self.interfaces] or ["127.0.0.1 (Loopback)"]
        self.ip_var = tk.StringVar(value=ip_values[0])
        self.ip_combo = ttk.Combobox(self.host_card, textvariable=self.ip_var, values=ip_values, state="readonly")
        self.ip_combo.pack(fill="x", pady=(8, 8))

        btn_row = tk.Frame(self.host_card)
        btn_row.pack(fill="x")
        self.start_btn = tk.Button(btn_row, text="Start", font=("Segoe UI", 9, "bold"), relief="flat", padx=16, pady=6, cursor="hand2", command=self.toggle_server)
        self.start_btn.pack(side="left", padx=(0, 8))
        self.new_code_btn = tk.Button(btn_row, text="New code", font=("Segoe UI", 9, "bold"), relief="flat", padx=14, pady=6, cursor="hand2", command=self.generate_pair_code)
        self.new_code_btn.pack(side="left")

        self.url_label = tk.Label(self.host_card, text="Not hosting", font=("Consolas", 9), anchor="w")
        self.url_label.pack(fill="x", pady=(8, 2))
        self.fp_label = tk.Label(self.host_card, text="TLS SHA-256: --", font=("Consolas", 8), anchor="w")
        self.fp_label.pack(fill="x")

        # Monitoring card
        self.mon_card = tk.Frame(left, padx=14, pady=12, highlightthickness=1)
        self.mon_card.pack(fill="x", pady=(10, 0))
        tk.Label(self.mon_card, text="Live System Monitor", font=("Segoe UI", 10, "bold"), anchor="w").pack(fill="x")
        self.mon_grid = tk.Frame(self.mon_card)
        self.mon_grid.pack(fill="x", pady=(8, 0))
        self.cpu_val = self._make_metric(self.mon_grid, "CPU", 0, 0)
        self.ram_val = self._make_metric(self.mon_grid, "RAM", 0, 1)
        self.gpu_val = self._make_metric(self.mon_grid, "GPU", 1, 0)
        self.temp_val = self._make_metric(self.mon_grid, "Temps", 1, 1)

        # Scheduled power banner
        self.power_banner = tk.Frame(left, padx=12, pady=8, highlightthickness=1)
        self.power_lbl = tk.Label(self.power_banner, text="", font=("Segoe UI", 9, "bold"))
        self.power_lbl.pack(side="left")
        self.power_cancel_btn = tk.Button(self.power_banner, text="Cancel", relief="flat", command=self._cancel_power)
        self.power_cancel_btn.pack(side="right")

        # Right column: QR code + pairing code countdown
        self.qr_card = tk.Frame(page, width=258, padx=14, pady=12, highlightthickness=1)
        self.qr_card.pack(side="right", fill="y")
        self.qr_card.pack_propagate(False)
        tk.Label(self.qr_card, text="Pair Smartphone", font=("Segoe UI", 10, "bold")).pack()
        self.qr_box = tk.Frame(self.qr_card, width=204, height=204, bg="#121619", highlightthickness=1)
        self.qr_box.pack(pady=10)
        self.qr_box.pack_propagate(False)
        self.qr_label = tk.Label(self.qr_box, text="Press Start\nthen New code", font=("Segoe UI", 9), justify="center")
        self.qr_label.pack(fill="both", expand=True)
        self.code_label = tk.Label(self.qr_card, text="------", font=("Consolas", 18, "bold"))
        self.code_label.pack()
        self.expiry_label = tk.Label(self.qr_card, text="Expires in: --", font=("Segoe UI", 9))
        self.expiry_label.pack(pady=(4, 0))

        return page

    def _make_metric(self, parent: tk.Frame, title: str, row: int, col: int) -> tk.Label:
        box = tk.Frame(parent, padx=8, pady=6)
        box.grid(row=row, column=col, sticky="ew", padx=4, pady=4)
        parent.columnconfigure(col, weight=1)
        tk.Label(box, text=title, font=("Segoe UI", 8), anchor="w").pack(fill="x")
        val = tk.Label(box, text="--", font=("Segoe UI", 12, "bold"), anchor="w")
        val.pack(fill="x")
        return val

    def _build_devices_page(self) -> tk.Frame:
        page = tk.Frame(self.body)
        card = tk.Frame(page, padx=14, pady=12, highlightthickness=1)
        card.pack(fill="both", expand=True)
        tk.Label(card, text="Paired Devices", font=("Segoe UI", 11, "bold"), anchor="w").pack(fill="x")
        tk.Label(card, text="Only trusted phones on your home Wi-Fi should remain paired.", font=("Segoe UI", 9), anchor="w").pack(fill="x", pady=(2, 10))
        self.devices_list_frame = tk.Frame(card)
        self.devices_list_frame.pack(fill="both", expand=True)
        return page

    def _build_files_page(self) -> tk.Frame:
        page = tk.Frame(self.body)
        card = tk.Frame(page, padx=14, pady=12, highlightthickness=1)
        card.pack(fill="both", expand=True)
        tk.Label(card, text="Shared Folder", font=("Segoe UI", 11, "bold"), anchor="w").pack(fill="x")
        tk.Label(card, text="Paired phones can browse, upload, rename and delete inside this single folder only.", font=("Segoe UI", 9), anchor="w").pack(fill="x", pady=(2, 10))

        self.shared_path_lbl = tk.Label(card, text=self.store.get("shared_folder"), font=("Consolas", 9), anchor="w", wraplength=660, justify="left", padx=8, pady=8)
        self.shared_path_lbl.pack(fill="x", pady=(0, 12))

        row = tk.Frame(card)
        row.pack(fill="x")
        self.choose_dir_btn = tk.Button(row, text="Choose folder", font=("Segoe UI", 9, "bold"), relief="flat", padx=12, pady=6, cursor="hand2", command=self._choose_shared_folder)
        self.choose_dir_btn.pack(side="left", padx=(0, 8))
        self.open_dir_btn = tk.Button(row, text="Open folder", font=("Segoe UI", 9, "bold"), relief="flat", padx=12, pady=6, cursor="hand2", command=self._open_shared_folder)
        self.open_dir_btn.pack(side="left", padx=(0, 8))
        self.add_files_btn = tk.Button(row, text="Add files", font=("Segoe UI", 9, "bold"), relief="flat", padx=12, pady=6, cursor="hand2", command=self._add_files)
        self.add_files_btn.pack(side="left", padx=(0, 8))
        self.restore_dir_btn = tk.Button(row, text="Restore default", font=("Segoe UI", 9), relief="flat", padx=12, pady=6, cursor="hand2", command=self._restore_shared_folder)
        self.restore_dir_btn.pack(side="left")

        return page

    def _build_settings_page(self) -> tk.Frame:
        page = tk.Frame(self.body)
        card = tk.Frame(page, padx=14, pady=12, highlightthickness=1)
        card.pack(fill="both", expand=True)

        top = tk.Frame(card)
        top.pack(fill="x")
        tk.Label(top, text="Settings", font=("Segoe UI", 12, "bold")).pack(side="left")
        self.back_btn = tk.Button(top, text="← Back", font=("Segoe UI", 9, "bold"), relief="flat", padx=12, pady=4, cursor="hand2", command=self.close_settings)
        self.back_btn.pack(side="right")

        # Appearance mode
        tk.Label(card, text="Appearance", font=("Segoe UI", 10, "bold"), anchor="w").pack(fill="x", pady=(14, 6))
        mode_row = tk.Frame(card)
        mode_row.pack(fill="x")
        self.mode_buttons: dict[str, tk.Button] = {}
        for mode in APPEARANCE_MODES:
            b = tk.Button(mode_row, text=mode, font=("Segoe UI", 9, "bold"), relief="flat", padx=14, pady=5, cursor="hand2", command=lambda m=mode: self.set_mode(m))
            b.pack(side="left", padx=(0, 6))
            self.mode_buttons[mode] = b

        # Accent swatches
        tk.Label(card, text="Accent Color", font=("Segoe UI", 10, "bold"), anchor="w").pack(fill="x", pady=(12, 6))
        acc_row = tk.Frame(card)
        acc_row.pack(fill="x")
        self.accent_buttons: dict[str, tk.Button] = {}
        for name, spec in ACCENT_COLORS.items():
            b = tk.Button(
                acc_row,
                text=name,
                bg=spec["primary"],
                fg=spec["on"],
                activebackground=spec["hover"],
                font=("Segoe UI", 8, "bold"),
                relief="flat",
                padx=10,
                pady=5,
                cursor="hand2",
                command=lambda n=name: self.set_accent(n),
            )
            b.pack(side="left", padx=(0, 6))
            self.accent_buttons[name] = b

        # Options
        tk.Label(card, text="Behavior", font=("Segoe UI", 10, "bold"), anchor="w").pack(fill="x", pady=(16, 6))
        self.tray_var = tk.BooleanVar(value=bool(self.store.get("minimize_to_tray", True)))
        self.tray_chk = tk.Checkbutton(card, text="Minimize to system tray when closing window", variable=self.tray_var, command=lambda: self.store.set("minimize_to_tray", self.tray_var.get()), anchor="w")
        self.tray_chk.pack(fill="x")
        self.autostart_var = tk.BooleanVar(value=bool(self.store.get("auto_start_hosting", False)))
        self.autostart_chk = tk.Checkbutton(card, text="Start hosting automatically when app opens (opt-in)", variable=self.autostart_var, command=lambda: self.store.set("auto_start_hosting", self.autostart_var.get()), anchor="w")
        self.autostart_chk.pack(fill="x")

        port_row = tk.Frame(card)
        port_row.pack(fill="x", pady=(8, 0))
        tk.Label(port_row, text="Listening Port (LAN-only):", font=("Segoe UI", 9)).pack(side="left")
        self.port_var = tk.StringVar(value=str(self.store.get("port", DEFAULT_PORT)))
        self.port_entry = tk.Entry(port_row, textvariable=self.port_var, width=8, font=("Consolas", 9), relief="flat", highlightthickness=1)
        self.port_entry.pack(side="left", padx=(8, 6))
        self.save_port_btn = tk.Button(port_row, text="Save", font=("Segoe UI", 8, "bold"), relief="flat", padx=10, pady=2, cursor="hand2", command=self._save_port)
        self.save_port_btn.pack(side="left")
        tk.Label(port_row, text="   Off-site VPN: Disabled", font=("Segoe UI", 9)).pack(side="left")

        # About
        tk.Label(card, text="About", font=("Segoe UI", 10, "bold"), anchor="w").pack(fill="x", pady=(18, 4))
        tk.Label(
            card,
            text=(
                f"{APP_NAME} {WINDOWS_VERSION}\n"
                f"Created by {APP_AUTHOR}\n\n"
                "Local-network desktop control, monitoring & file transfer.\n"
                "Secured with TLS, Windows DPAPI, and single-use pairing codes."
            ),
            font=("Segoe UI", 9),
            justify="left",
            anchor="w",
        ).pack(fill="x")
        return page

    # ------------------------------------------------------------------
    # Navigation & Theme
    # ------------------------------------------------------------------

    def _show_tab(self, tab: str) -> None:
        self.in_settings = False
        self.active_tab = tab
        self._last_tab = tab
        for name, frame in self.pages.items():
            if name == tab:
                frame.pack(fill="both", expand=True)
            else:
                frame.pack_forget()
        self.settings_btn.config(text="Settings")
        self._recolor_nav()
        if tab == "Devices":
            self._refresh_devices()

    def toggle_settings(self) -> None:
        if self.in_settings:
            self.close_settings()
        else:
            self.in_settings = True
            for name, frame in self.pages.items():
                if name == "Settings":
                    frame.pack(fill="both", expand=True)
                else:
                    frame.pack_forget()
            self.settings_btn.config(text="← Back")
            self._recolor_nav()

    def close_settings(self) -> None:
        self._show_tab(self._last_tab)

    def set_mode(self, mode: str) -> None:
        self.store.set("appearance_mode", mode)
        self.theme = resolve_theme(mode, self.store.get("accent_color", "Green"))
        self.apply_theme()

    def set_accent(self, accent: str) -> None:
        self.store.set("accent_color", accent)
        self.theme = resolve_theme(self.store.get("appearance_mode", "AMOLED"), accent)
        self.apply_theme()

    def _recolor_nav(self) -> None:
        t = self.theme
        for name, btn in self.nav_buttons.items():
            is_sel = (not self.in_settings) and (self.active_tab == name)
            btn.config(
                bg=t["accent_soft"] if is_sel else t["bg"],
                fg=t["accent"] if is_sel else t["text_muted"],
                activebackground=t["surface_alt"],
                activeforeground=t["text"],
            )

    def _paint_tree(self, widget: tk.Widget, bg: str, fg: str, muted: str, border: str, card_bg: str) -> None:
        for child in widget.winfo_children():
            cls = child.winfo_class()
            if cls == "Frame":
                use_card = int(child.cget("highlightthickness") or 0) > 0
                c_bg = card_bg if use_card else bg
                child.config(bg=c_bg, highlightbackground=border, highlightcolor=border)
                self._paint_tree(child, c_bg, fg, muted, border, card_bg)
            elif cls == "Label":
                child.config(bg=bg, fg=fg)
            elif cls == "Checkbutton":
                child.config(bg=bg, fg=fg, selectcolor=card_bg, activebackground=bg, activeforeground=fg)
            elif cls == "Button" and child not in self.accent_buttons.values():
                child.config(bg=self.theme["surface_alt"], fg=fg, activebackground=self.theme["border"], activeforeground=fg)

    def apply_theme(self) -> None:
        t = self.theme
        self.root.configure(bg=t["bg"])
        self.header.configure(bg=t["surface"])
        self.nav_bar.configure(bg=t["bg"])
        self.body.configure(bg=t["bg"])
        self.footer.configure(bg=t["surface"])
        self.brand_label.configure(bg=t["surface"], fg=t["text"])
        self.footer_lbl.configure(bg=t["surface"], fg=t["text_muted"])
        self.status_badge.configure(bg=t["surface_alt"], fg=t["accent"] if (self.server and self.server.is_running) else t["text_muted"])
        self.settings_btn.configure(bg=t["surface_alt"], fg=t["text"], activebackground=t["border"], activeforeground=t["text"])

        for page in self.pages.values():
            page.config(bg=t["bg"])
            self._paint_tree(page, t["bg"], t["text"], t["text_muted"], t["border"], t["surface"])

        # Highlight primary action buttons & selected mode/accent
        self.start_btn.config(bg=t["accent"], fg=t["accent_on"], activebackground=t["accent_hover"], activeforeground=t["accent_on"])
        self.shared_path_lbl.config(bg=t["surface_alt"], fg=t["text"])
        self.port_entry.config(bg=t["surface_alt"], fg=t["text"], insertbackground=t["text"], highlightbackground=t["border"], highlightcolor=t["accent"])
        for m, btn in self.mode_buttons.items():
            sel = m == t["mode"]
            btn.config(bg=t["accent_soft"] if sel else t["surface_alt"], fg=t["accent"] if sel else t["text"])
        for name, btn in self.accent_buttons.items():
            btn.config(relief="solid" if name == t["accent_name"] else "flat", bd=2 if name == t["accent_name"] else 0)

        self.qr_box.config(bg=t["surface_alt"], highlightbackground=t["border"])
        self._recolor_nav()
        apply_dwm_titlebar(self.root, t)

    # ------------------------------------------------------------------
    # Hosting & Pairing Lifecycle
    # ------------------------------------------------------------------

    def _selected_interface(self) -> dict[str, Any]:
        idx = max(0, self.ip_combo.current())
        if idx < len(self.interfaces):
            return self.interfaces[idx]
        return {"interface": "Loopback", "ip": "127.0.0.1", "netmask": "255.0.0.0"}

    def _ensure_loop(self) -> None:
        if self.loop is not None and self.loop_thread and self.loop_thread.is_alive():
            return
        self.loop = asyncio.new_event_loop()
        self.loop_thread = threading.Thread(target=self.loop.run_forever, daemon=True)
        self.loop_thread.start()

    def _save_port(self) -> None:
        if self.server and self.server.is_running:
            messagebox.showwarning(APP_NAME, "Stop hosting before changing the listening port.")
            return
        try:
            port = int(self.port_var.get().strip())
            if not (1024 <= port <= 65535):
                raise ValueError
        except ValueError:
            messagebox.showerror(APP_NAME, "Enter a valid port number between 1024 and 65535.")
            return
        self.store.set("port", port)
        messagebox.showinfo(APP_NAME, f"Listening port saved as {port}.")

    def toggle_server(self) -> None:
        if self._starting:
            return
        if self.server and self.server.is_running:
            self._stop_server()
        else:
            self._start_server()

    def _start_server(self) -> None:
        if self._starting or (self.server and self.server.is_running):
            return
        self._starting = True
        self.start_btn.config(state="disabled", text="Starting…")
        self.root.update_idletasks()
        try:
            iface = self._selected_interface()
            shared = Path(self.store.get("shared_folder"))
            port = int(self.store.get("port", DEFAULT_PORT))
            self.store.set("bind_ip", iface["ip"])
            self._ensure_loop()
            assert self.loop is not None

            candidate = RemoteHostServer(
                data_dir=self.store.data_dir,
                shared_folder=shared,
                bind_ip=iface["ip"],
                netmask=iface["netmask"],
                port=port,
                # Never call root.after() from the asyncio thread while main thread waits on fut.result().
                on_event=lambda kind, payload: self._event_queue.put((kind, payload)),
            )
            fut = asyncio.run_coroutine_threadsafe(candidate.start(), self.loop)
            fut.result(timeout=6.0)
            self.server = candidate
        except OSError as exc:
            if getattr(exc, "errno", None) in (10048, 98, 48):
                port = int(self.store.get("port", DEFAULT_PORT))
                messagebox.showerror(
                    APP_NAME,
                    f"Port {port} is already in use (another MyPC Remote window may already be hosting).\n\n"
                    f"Close the other window, or change the Listening Port in Settings (e.g. {port + 1}).",
                )
            else:
                messagebox.showerror(APP_NAME, f"Could not start HTTPS host:\n{type(exc).__name__}: {exc}")
            self.start_btn.config(state="normal", text="Start")
            return
        except Exception as exc:
            messagebox.showerror(APP_NAME, f"Could not start HTTPS host:\n{type(exc).__name__}: {exc}")
            self.start_btn.config(state="normal", text="Start")
            return
        finally:
            self._starting = False

        self.start_btn.config(state="normal", text="Stop")
        self.status_badge.config(text="● Hosting", fg=self.theme["accent"])
        self.url_label.config(text=self.server.origin)
        self.fp_label.config(text=f"TLS SHA-256: {self.server.tls_info['fingerprint_display']}")
        self.generate_pair_code()

    def _stop_server(self) -> None:
        if self.server and self.loop:
            fut = asyncio.run_coroutine_threadsafe(self.server.stop(), self.loop)
            try:
                fut.result(timeout=4.0)
            except Exception:
                pass
        self.server = None
        self.start_btn.config(text="Start")
        self.status_badge.config(text="● Stopped", fg=self.theme["text_muted"])
        self.url_label.config(text="Not hosting")
        self.code_label.config(text="------")
        self.expiry_label.config(text="Expires in: --")
        self.qr_label.config(image="", text="Press Start\nthen New code", width=0, height=0, bg=self.theme["surface_alt"], fg=self.theme["text"])
        self.qr_box.config(bg=self.theme["surface_alt"])
        self._qr_photo = None

    def generate_pair_code(self) -> None:
        if not self.server or not self.server.is_running:
            messagebox.showinfo(APP_NAME, "Press Start first to begin local hosting.")
            return
        code, exp = self.server.pairing.generate_code()
        payload = build_pairing_payload(self.server.origin, code, self.server.tls_info["fingerprint_sha256"], exp)
        img = render_qr_image(payload, size=192, fg="#000000", bg="#ffffff")
        self._qr_photo = ImageTk.PhotoImage(img)
        self.qr_box.config(bg="#ffffff")
        self.qr_label.config(image=self._qr_photo, text="", width=0, height=0, bg="#ffffff", bd=0)
        self.code_label.config(text=code)

    def _handle_server_event(self, kind: str, _payload: Any) -> None:
        if kind in ("devices_changed", "connection"):
            if self.active_tab == "Devices":
                self._refresh_devices()

    def _refresh_devices(self) -> None:
        for w in self.devices_list_frame.winfo_children():
            w.destroy()
        if not self.server:
            tk.Label(self.devices_list_frame, text="Start hosting to view paired devices.", bg=self.theme["surface"], fg=self.theme["text_muted"]).pack(anchor="w")
            return
        devices = self.server.pairing.list_devices()
        online = set(self.server.active_device_ids())
        if not devices:
            tk.Label(self.devices_list_frame, text="No devices paired yet.", bg=self.theme["surface"], fg=self.theme["text_muted"]).pack(anchor="w")
            return
        for d in devices:
            row = tk.Frame(self.devices_list_frame, bg=self.theme["surface_alt"], padx=10, pady=8)
            row.pack(fill="x", pady=3)
            state = "Online" if d["device_id"] in online else "Offline"
            tk.Label(row, text=f"{d['name']}  ({state})", bg=self.theme["surface_alt"], fg=self.theme["text"], font=("Segoe UI", 9, "bold")).pack(side="left")
            btn = tk.Button(
                row,
                text="Revoke",
                bg=self.theme["surface"],
                fg=self.theme["danger"],
                relief="flat",
                command=lambda did=d["device_id"]: self._revoke(did),
            )
            btn.pack(side="right")

    def _revoke(self, device_id: str) -> None:
        if self.server and self.loop:
            asyncio.run_coroutine_threadsafe(self.server.revoke_device(device_id), self.loop)
            self.root.after(200, self._refresh_devices)

    def _choose_shared_folder(self) -> None:
        if self.server and self.server.is_running:
            messagebox.showwarning(APP_NAME, "Stop hosting before changing the shared folder.")
            return
        picked = filedialog.askdirectory(title="Select Shared Folder for MyPC Remote")
        if not picked:
            return
        if not messagebox.askyesno(APP_NAME, f"Authorize paired phones to access:\n\n{picked}\n\nContinue?"):
            return
        self.store.set("shared_folder", picked)
        self.shared_path_lbl.config(text=picked)

    def _open_shared_folder(self) -> None:
        folder = Path(self.store.get("shared_folder"))
        folder.mkdir(parents=True, exist_ok=True)
        if sys.platform == "win32":
            os.startfile(str(folder))  # type: ignore[attr-defined]
        else:
            subprocess.Popen(["xdg-open", str(folder)])

    def _restore_shared_folder(self) -> None:
        if self.server and self.server.is_running:
            messagebox.showwarning(APP_NAME, "Stop hosting before restoring the default folder.")
            return
        default_dir = self.store.data_dir / "Shared"
        default_dir.mkdir(parents=True, exist_ok=True)
        self.store.set("shared_folder", str(default_dir))
        self.shared_path_lbl.config(text=str(default_dir))

    def _add_files(self) -> None:
        paths = filedialog.askopenfilenames(title="Copy files into shared folder")
        if not paths:
            return
        dest_dir = Path(self.store.get("shared_folder"))
        dest_dir.mkdir(parents=True, exist_ok=True)
        copied = 0
        for p in paths:
            src = Path(p)
            dst = dest_dir / src.name
            if dst.exists():
                continue
            shutil.copy2(src, dst)
            copied += 1
        messagebox.showinfo(APP_NAME, f"Copied {copied} file(s) into the shared folder (existing files skipped).")

    def _cancel_power(self) -> None:
        if self.server:
            self.server.power.cancel()
            self.power_banner.pack_forget()

    def _drain_events(self) -> None:
        while True:
            try:
                kind, payload = self._event_queue.get_nowait()
            except queue.Empty:
                break
            self._handle_server_event(kind, payload)

    def _tick(self) -> None:
        try:
            self._drain_events()
            snap = self.monitor.snapshot()
            self.cpu_val.config(text=f"{snap['cpu_percent']}%")
            self.ram_val.config(text=f"{snap['ram_percent']}%")
            self.gpu_val.config(text=f"{snap['gpu_percent']}%" if snap["gpu_percent"] is not None else "N/A")
            temps = []
            if snap["cpu_temp_c"] is not None:
                temps.append(f"CPU {snap['cpu_temp_c']:.0f}°C")
            if snap["gpu_temp_c"] is not None:
                temps.append(f"GPU {snap['gpu_temp_c']:.0f}°C")
            self.temp_val.config(text=" · ".join(temps) if temps else "No sensor")

            if self.server and self.server.is_running:
                info = self.server.pairing.get_active_code_info()
                if info["active"]:
                    self.expiry_label.config(text=f"Expires in: {info['expires_in']}s")
                elif info.get("had_code"):
                    self.code_label.config(text="EXPIRED")
                    self.expiry_label.config(text="Press New code")
                else:
                    self.code_label.config(text="------")
                    self.expiry_label.config(text="Press New code")
                pwr = self.server.power.status()
                if pwr["scheduled"]:
                    self.power_lbl.config(text=f"Scheduled {pwr['action']} in {pwr['remaining_sec']}s")
                    self.power_banner.pack(fill="x", pady=(10, 0))
                else:
                    self.power_banner.pack_forget()
        except Exception:
            pass
        self.root.after(1000, self._tick)

    def _init_tray(self) -> None:
        try:
            import pystray  # type: ignore

            img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
            d = ImageDraw.Draw(img)
            d.rounded_rectangle([4, 8, 60, 46], radius=8, fill=(15, 46, 28, 255), outline=(34, 197, 94, 255), width=4)
            d.polygon([(26, 18), (42, 27), (26, 36)], fill=(74, 222, 128, 255))
            d.rectangle([24, 48, 40, 54], fill=(34, 197, 94, 255))
            d.rectangle([18, 54, 46, 58], fill=(34, 197, 94, 255))
            menu = pystray.Menu(
                pystray.MenuItem("Open MyPC Remote", lambda _icon, _item: self.root.after(0, self._restore_from_tray), default=True),
                pystray.MenuItem("Quit", lambda _icon, _item: self.root.after(0, self._quit_app)),
            )
            self._tray_icon = pystray.Icon("voidlink", img, APP_NAME, menu)
            threading.Thread(target=self._tray_icon.run, daemon=True).start()
        except Exception:
            self._tray_icon = None

    def _restore_from_tray(self) -> None:
        self.root.deiconify()
        self.root.lift()
        try:
            self.root.focus_force()
        except Exception:
            pass

    def _quit_app(self) -> None:
        self._quitting = True
        if self._tray_icon is not None:
            try:
                self._tray_icon.stop()
            except Exception:
                pass
            self._tray_icon = None
        self._stop_server()
        if self.loop:
            self.loop.call_soon_threadsafe(self.loop.stop)
        self.root.destroy()

    def _on_close(self) -> None:
        if not self.smoke and not self._quitting and self._tray_icon is not None and bool(self.store.get("minimize_to_tray", True)):
            self.root.withdraw()
            return
        self._quit_app()

    def run_smoke_check(self) -> dict[str, Any]:
        """Verify UI layout stability & DWM theming offline without listening."""
        self.root.update()
        w0, h0 = self.root.winfo_width(), self.root.winfo_height()
        self.toggle_settings()
        self.root.update()
        w1, h1 = self.root.winfo_width(), self.root.winfo_height()
        self.close_settings()
        self.root.update()
        w2, h2 = self.root.winfo_width(), self.root.winfo_height()
        dwm_ok = apply_dwm_titlebar(self.root, self.theme)
        self.root.destroy()
        return {
            "home_size": (w0, h0),
            "settings_size": (w1, h1),
            "after_back_size": (w2, h2),
            "size_stable": (w0, h0) == (w1, h1) == (w2, h2),
            "settings_tab_duplicated": "Settings" in self.nav_buttons,
            "dwm_applied": dwm_ok,
        }


def main() -> None:
    parser = argparse.ArgumentParser(description=f"{APP_NAME} by {APP_AUTHOR}")
    parser.add_argument("--smoke", action="store_true", help="Run offline UI smoke verification and exit.")
    args = parser.parse_args()

    if args.smoke:
        with tempfile.TemporaryDirectory(prefix="mypc-agy-smoke-") as tmp:
            app = MyPCRemoteApp(data_dir=Path(tmp), smoke=True)
            result = app.run_smoke_check()
            print(result)
            if not result["size_stable"] or result["settings_tab_duplicated"]:
                sys.exit(1)
        return

    app = MyPCRemoteApp()
    app.root.mainloop()


if __name__ == "__main__":
    main()
