"""
Configuration, theme definitions, and private network helpers for MyPC Remote.
Developed by PRxVoidBorn.
"""

from __future__ import annotations

import ipaddress
import json
import os
import socket
import tempfile
from pathlib import Path
from typing import Any

import psutil

from . import DATA_DIR_NAME, DEFAULT_PORT

APPEARANCE_MODES = ("Light", "Dark", "AMOLED")

# Slightly lifted emerald for Green so it pops cleanly on AMOLED without looking neon.
ACCENT_COLORS: dict[str, dict[str, str]] = {
    "Red": {"primary": "#ef4444", "hover": "#f87171", "soft": "#3a1618", "soft_light": "#fee2e2", "on": "#ffffff"},
    "Orange": {"primary": "#f97316", "hover": "#fb923c", "soft": "#3b2010", "soft_light": "#ffedd5", "on": "#111111"},
    "Yellow": {"primary": "#eab308", "hover": "#facc15", "soft": "#382f0d", "soft_light": "#fef9c3", "on": "#111111"},
    "Green": {"primary": "#22c55e", "hover": "#4ade80", "soft": "#0f2e1c", "soft_light": "#dcfce7", "on": "#052e16"},
    "Blue": {"primary": "#3b82f6", "hover": "#60a5fa", "soft": "#112540", "soft_light": "#dbeafe", "on": "#ffffff"},
    "Violet": {"primary": "#8b5cf6", "hover": "#a78bfa", "soft": "#241740", "soft_light": "#ede9fe", "on": "#ffffff"},
    "Indigo": {"primary": "#6366f1", "hover": "#818cf8", "soft": "#1a1c42", "soft_light": "#e0e7ff", "on": "#ffffff"},
}

MODE_PALETTES: dict[str, dict[str, Any]] = {
    "Light": {
        "bg": "#f3f5f8",
        "surface": "#ffffff",
        "surface_alt": "#e9edf3",
        "surface_glass": "#f8fafc",
        "border": "#d5dce6",
        "text": "#0f172a",
        "text_muted": "#475569",
        "titlebar_bg": "#f3f5f8",
        "titlebar_text": "#0f172a",
        "immersive_dark": False,
        "danger": "#dc2626",
        "warning": "#d97706",
    },
    "Dark": {
        "bg": "#0f141b",
        "surface": "#161d26",
        "surface_alt": "#1e2733",
        "surface_glass": "#1a2330",
        "border": "#2a3545",
        "text": "#f1f5f9",
        "text_muted": "#94a3b8",
        "titlebar_bg": "#0f141b",
        "titlebar_text": "#f1f5f9",
        "immersive_dark": True,
        "danger": "#f87171",
        "warning": "#fbbf24",
    },
    "AMOLED": {
        "bg": "#000000",
        "surface": "#0a0c0e",
        "surface_alt": "#121619",
        "surface_glass": "#0e1114",
        "border": "#1f262b",
        "text": "#f4f7f5",
        "text_muted": "#b2bfb8",
        "titlebar_bg": "#000000",
        "titlebar_text": "#f4f7f5",
        "immersive_dark": True,
        "danger": "#f87171",
        "warning": "#fbbf24",
    },
}


def default_data_dir() -> Path:
    local_app = os.environ.get("LOCALAPPDATA")
    if local_app:
        return Path(local_app) / DATA_DIR_NAME
    return Path.home() / f".{DATA_DIR_NAME}"


def resolve_theme(mode: str, accent: str) -> dict[str, Any]:
    safe_mode = mode if mode in MODE_PALETTES else "AMOLED"
    safe_accent = accent if accent in ACCENT_COLORS else "Green"
    base = dict(MODE_PALETTES[safe_mode])
    acc = ACCENT_COLORS[safe_accent]
    base["mode"] = safe_mode
    base["accent_name"] = safe_accent
    base["accent"] = acc["primary"]
    base["accent_hover"] = acc["hover"]
    base["accent_soft"] = acc["soft_light"] if safe_mode == "Light" else acc["soft"]
    base["accent_on"] = acc["on"]
    return base


def default_settings(data_dir: Path) -> dict[str, Any]:
    shared_default = data_dir / "Shared"
    return {
        "appearance_mode": "AMOLED",
        "accent_color": "Green",
        "port": DEFAULT_PORT,
        "bind_ip": "",
        "shared_folder": str(shared_default),
        "launch_at_signin": False,
        "minimize_to_tray": True,
        "auto_start_hosting": False,
        "default_resolution": "720p",
        "default_quality": "Balanced",
        "sensor_fullscreen": True,
        "pc_auto_rotate": False,
        "vpn_enabled": False,  # Postponed by owner decision; kept disabled.
    }


class SettingsStore:
    """Thread-safe atomic JSON settings store scoped to a data directory."""

    def __init__(self, data_dir: Path | None = None) -> None:
        self.data_dir = Path(data_dir) if data_dir else default_data_dir()
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.path = self.data_dir / "settings.json"
        self.data = self._load()

    def _load(self) -> dict[str, Any]:
        defaults = default_settings(self.data_dir)
        if not self.path.exists():
            shared = Path(defaults["shared_folder"])
            shared.mkdir(parents=True, exist_ok=True)
            return defaults
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                merged = dict(defaults)
                merged.update(raw)
                # Ensure legacy/unknown appearance values fall back gracefully.
                if merged["appearance_mode"] not in APPEARANCE_MODES:
                    merged["appearance_mode"] = "Dark"
                if merged["accent_color"] not in ACCENT_COLORS:
                    merged["accent_color"] = "Green"
                # Keep off-site VPN disabled per project decision.
                merged["vpn_enabled"] = False
                return merged
        except (OSError, json.JSONDecodeError):
            pass
        return defaults

    def save(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(self.data, indent=2, sort_keys=True)
        fd, tmp_name = tempfile.mkstemp(prefix=".settings-", suffix=".tmp", dir=str(self.data_dir))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(payload)
            os.replace(tmp_name, self.path)
        finally:
            if os.path.exists(tmp_name):
                try:
                    os.remove(tmp_name)
                except OSError:
                    pass

    def get(self, key: str, default: Any = None) -> Any:
        return self.data.get(key, default)

    def set(self, key: str, value: Any) -> None:
        if key == "vpn_enabled":
            value = False
        self.data[key] = value
        self.save()


def is_private_lan_ip(ip_str: str) -> bool:
    """Return True if ip_str is a private RFC1918 IPv4 address (not loopback/link-local/public)."""
    try:
        addr = ipaddress.ip_address(ip_str)
    except ValueError:
        return False
    return (
        isinstance(addr, ipaddress.IPv4Address)
        and addr.is_private
        and not addr.is_loopback
        and not addr.is_link_local
        and not addr.is_multicast
        and not addr.is_unspecified
    )


def discover_private_interfaces() -> list[dict[str, Any]]:
    """List active private IPv4 interfaces with their subnet for LAN-only hosting."""
    results: list[dict[str, Any]] = []
    stats = psutil.net_if_stats()
    addrs = psutil.net_if_addrs()
    for name, addr_list in addrs.items():
        if_stat = stats.get(name)
        if if_stat and not if_stat.isup:
            continue
        for entry in addr_list:
            if entry.family == socket.AF_INET and is_private_lan_ip(entry.address):
                mask = entry.netmask or "255.255.255.0"
                try:
                    net = ipaddress.IPv4Network(f"{entry.address}/{mask}", strict=False)
                except ValueError:
                    continue
                results.append(
                    {
                        "interface": name,
                        "ip": entry.address,
                        "netmask": mask,
                        "cidr": str(net),
                    }
                )
    results.sort(key=lambda item: (item["interface"].lower(), item["ip"]))
    return results


def is_same_subnet_or_loopback(client_ip: str, server_ip: str, netmask: str = "255.255.255.0") -> bool:
    """Allow connections only from the server's private LAN subnet (or loopback in tests)."""
    try:
        client = ipaddress.ip_address(client_ip)
        server = ipaddress.ip_address(server_ip)
    except ValueError:
        return False
    if client.is_loopback and server.is_loopback:
        return True
    if not (isinstance(client, ipaddress.IPv4Address) and isinstance(server, ipaddress.IPv4Address)):
        return False
    if not (client.is_private and not client.is_link_local):
        return False
    try:
        network = ipaddress.IPv4Network(f"{server_ip}/{netmask}", strict=False)
    except ValueError:
        return False
    return client in network
