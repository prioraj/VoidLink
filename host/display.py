"""
Display enumeration and opt-in primary display rotation (exact 220-byte Windows DEVMODEW).
Rotation is always dry_run during automated tests.

Developed by PRxVoidBorn.
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import sys
from typing import Any

DM_DISPLAYORIENTATION = 0x00000080
DM_PELSWIDTH = 0x00080000
DM_PELSHEIGHT = 0x00100000
ENUM_CURRENT_SETTINGS = -1
DISP_CHANGE_SUCCESSFUL = 0
CDS_TEST = 0x00000002


class _POINTL(ctypes.Structure):
    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]


class _DEVMODEW(ctypes.Structure):
    """Exact 220-byte Windows x64 DEVMODEW layout matching wingdi.h."""

    _fields_ = [
        ("dmDeviceName", wt.WCHAR * 32),
        ("dmSpecVersion", wt.WORD),
        ("dmDriverVersion", wt.WORD),
        ("dmSize", wt.WORD),
        ("dmDriverExtra", wt.WORD),
        ("dmFields", wt.DWORD),
        ("dmPosition", _POINTL),
        ("dmDisplayOrientation", wt.DWORD),
        ("dmDisplayFixedOutput", wt.DWORD),
        ("dmColor", ctypes.c_short),
        ("dmDuplex", ctypes.c_short),
        ("dmYResolution", ctypes.c_short),
        ("dmTTOption", ctypes.c_short),
        ("dmCollate", ctypes.c_short),
        ("dmFormName", wt.WCHAR * 32),
        ("dmLogPixels", wt.WORD),
        ("dmBitsPerPel", wt.DWORD),
        ("dmPelsWidth", wt.DWORD),
        ("dmPelsHeight", wt.DWORD),
        ("dmDisplayFlags", wt.DWORD),
        ("dmDisplayFrequency", wt.DWORD),
        ("dmICMMethod", wt.DWORD),
        ("dmICMIntent", wt.DWORD),
        ("dmMediaType", wt.DWORD),
        ("dmDitherType", wt.DWORD),
        ("dmReserved1", wt.DWORD),
        ("dmReserved2", wt.DWORD),
        ("dmPanningWidth", wt.DWORD),
        ("dmPanningHeight", wt.DWORD),
    ]


def _read_current_mode() -> _DEVMODEW | None:
    if sys.platform != "win32":
        return None
    dm = _DEVMODEW()
    dm.dmSize = ctypes.sizeof(_DEVMODEW)
    if ctypes.windll.user32.EnumDisplaySettingsW(None, ENUM_CURRENT_SETTINGS, ctypes.byref(dm)):
        return dm
    return None


def list_displays(synthetic: bool = False) -> list[dict[str, Any]]:
    if synthetic:
        return [{"index": 1, "left": 0, "top": 0, "width": 1280, "height": 720, "primary": True}]
    try:
        import mss  # type: ignore

        with mss.mss() as sct:
            items: list[dict[str, Any]] = []
            for idx, mon in enumerate(sct.monitors[1:], start=1):
                items.append(
                    {
                        "index": idx,
                        "left": int(mon["left"]),
                        "top": int(mon["top"]),
                        "width": int(mon["width"]),
                        "height": int(mon["height"]),
                        "primary": idx == 1,
                    }
                )
            if items:
                return items
    except Exception:
        pass
    return [{"index": 1, "left": 0, "top": 0, "width": 1920, "height": 1080, "primary": True}]


class DisplayManager:
    """Tracks real initial display orientation and applies fast, non-persistent rotation."""

    VALID_TARGETS = (0, 1, 2, 3)

    def __init__(self, dry_run: bool = False) -> None:
        self.dry_run = dry_run or (sys.platform != "win32")
        initial = 0
        if not self.dry_run:
            dm = _read_current_mode()
            if dm is not None:
                initial = int(dm.dmDisplayOrientation)
        self._original_angle: int = initial
        self._current_angle: int = initial

    @property
    def current_angle(self) -> int:
        if not self.dry_run:
            dm = _read_current_mode()
            if dm is not None:
                self._current_angle = int(dm.dmDisplayOrientation)
        return self._current_angle

    def rotate_primary(self, target: Any, confirm: str = "primary") -> tuple[bool, str, int]:
        if confirm != "primary":
            return False, "Rotation confirmation required ('primary').", self._current_angle
        if target == "restore":
            new_angle = self._original_angle
        else:
            try:
                new_angle = int(target)
            except (TypeError, ValueError):
                return False, "Invalid rotation target.", self._current_angle
            if new_angle not in self.VALID_TARGETS:
                return False, "Rotation target must be 0, 1, 2, 3 or restore.", self._current_angle

        if self.dry_run:
            self._current_angle = new_angle
            return True, f"Simulated rotation to {new_angle * 90}°", self._current_angle

        try:
            dm = _read_current_mode()
            if dm is None:
                return False, "Unable to read current display settings.", self._current_angle

            old_angle = int(dm.dmDisplayOrientation)
            if old_angle == new_angle:
                self._current_angle = new_angle
                return True, f"Already at {new_angle * 90}°", new_angle

            if (old_angle - new_angle) % 2:
                dm.dmPelsWidth, dm.dmPelsHeight = dm.dmPelsHeight, dm.dmPelsWidth
            dm.dmDisplayOrientation = new_angle
            dm.dmFields = DM_DISPLAYORIENTATION | DM_PELSWIDTH | DM_PELSHEIGHT

            user32 = ctypes.windll.user32
            for flags in (CDS_TEST, 0):
                rc = user32.ChangeDisplaySettingsExW(None, ctypes.byref(dm), None, flags, None)
                if rc != DISP_CHANGE_SUCCESSFUL:
                    return False, f"Display driver rejected rotation (code {rc}).", old_angle

            self._current_angle = new_angle
            return True, f"Rotated to {new_angle * 90}°", self._current_angle
        except Exception as exc:
            return False, f"Rotation error: {exc}", self._current_angle
