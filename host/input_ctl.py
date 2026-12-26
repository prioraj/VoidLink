"""
Safe Windows remote input controller.
Uses Win32 SendInput only when dry_run=False.
Automated tests always run with dry_run=True so zero real input is emitted.

Developed by PRxVoidBorn.
"""

from __future__ import annotations

import ctypes
import sys
from typing import Any

# Virtual-key lookup for common remote controller keys
VK_MAP: dict[str, int] = {
    "enter": 0x0D,
    "return": 0x0D,
    "backspace": 0x08,
    "tab": 0x09,
    "escape": 0x1B,
    "esc": 0x1B,
    "space": 0x20,
    "left": 0x25,
    "up": 0x26,
    "right": 0x27,
    "down": 0x28,
    "delete": 0x2E,
    "home": 0x24,
    "end": 0x23,
    "pageup": 0x21,
    "pagedown": 0x22,
    "win": 0x5B,
    "ctrl": 0x11,
    "alt": 0x12,
    "shift": 0x10,
}

MOUSEEVENTF_MOVE = 0x0001
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_RIGHTDOWN = 0x0008
MOUSEEVENTF_RIGHTUP = 0x0010
MOUSEEVENTF_WHEEL = 0x0800
MOUSEEVENTF_HWHEEL = 0x1000
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004


def clamp_norm(val: float) -> float:
    return max(0.0, min(1.0, float(val)))


def norm_to_screen(x: float, y: float, rect: dict[str, int]) -> tuple[int, int]:
    left = int(rect.get("left", 0))
    top = int(rect.get("top", 0))
    width = max(1, int(rect.get("width", 1920)))
    height = max(1, int(rect.get("height", 1080)))
    px = left + int(round(clamp_norm(x) * (width - 1)))
    py = top + int(round(clamp_norm(y) * (height - 1)))
    return px, py


class InputController:
    """Translates validated mobile pointer/keyboard events to Win32 input."""

    def __init__(self, dry_run: bool = False) -> None:
        self.dry_run = dry_run or (sys.platform != "win32")
        self.recorded: list[dict[str, Any]] = []

    def _log(self, event: dict[str, Any]) -> None:
        if len(self.recorded) > 200:
            self.recorded = self.recorded[-100:]
        self.recorded.append(event)

    def handle(self, op: str, payload: dict[str, Any], monitor_rect: dict[str, int]) -> tuple[bool, str]:
        if op in ("move", "down", "up", "click", "double", "right"):
            try:
                nx = clamp_norm(payload.get("x", 0.5))
                ny = clamp_norm(payload.get("y", 0.5))
            except (TypeError, ValueError):
                return False, "Invalid coordinates"
            px, py = norm_to_screen(nx, ny, monitor_rect)
            if self.dry_run:
                self._log({"op": op, "px": px, "py": py})
                return True, "ok"
            user32 = ctypes.windll.user32
            user32.SetCursorPos(px, py)
            if op == "down":
                user32.mouse_event(MOUSEEVENTF_LEFTDOWN, 0, 0, 0, 0)
            elif op == "up":
                user32.mouse_event(MOUSEEVENTF_LEFTUP, 0, 0, 0, 0)
            elif op == "click":
                user32.mouse_event(MOUSEEVENTF_LEFTDOWN | MOUSEEVENTF_LEFTUP, 0, 0, 0, 0)
            elif op == "double":
                user32.mouse_event(MOUSEEVENTF_LEFTDOWN | MOUSEEVENTF_LEFTUP, 0, 0, 0, 0)
                user32.mouse_event(MOUSEEVENTF_LEFTDOWN | MOUSEEVENTF_LEFTUP, 0, 0, 0, 0)
            elif op == "right":
                user32.mouse_event(MOUSEEVENTF_RIGHTDOWN | MOUSEEVENTF_RIGHTUP, 0, 0, 0, 0)
            return True, "ok"

        if op == "relative":
            try:
                dx = max(-500, min(500, int(round(float(payload.get("dx", 0))))))
                dy = max(-500, min(500, int(round(float(payload.get("dy", 0))))))
            except (TypeError, ValueError):
                return False, "Invalid delta"
            if self.dry_run:
                self._log({"op": op, "dx": dx, "dy": dy})
                return True, "ok"
            ctypes.windll.user32.mouse_event(MOUSEEVENTF_MOVE, dx, dy, 0, 0)
            return True, "ok"

        if op == "wheel":
            try:
                amount = max(-1200, min(1200, int(round(float(payload.get("value", 0))))))
                horiz = bool(payload.get("horizontal", False))
            except (TypeError, ValueError):
                return False, "Invalid wheel value"
            if self.dry_run:
                self._log({"op": op, "value": amount, "horizontal": horiz})
                return True, "ok"
            flag = MOUSEEVENTF_HWHEEL if horiz else MOUSEEVENTF_WHEEL
            ctypes.windll.user32.mouse_event(flag, 0, 0, amount, 0)
            return True, "ok"

        if op == "key":
            key_name = str(payload.get("value", "")).strip().lower()
            if not key_name:
                return False, "Empty key"
            vk = VK_MAP.get(key_name)
            if vk is None and len(key_name) == 1 and key_name.isalnum():
                vk = ord(key_name.upper())
            if vk is None:
                return False, "Unsupported key"
            if self.dry_run:
                self._log({"op": op, "key": key_name, "vk": vk})
                return True, "ok"
            user32 = ctypes.windll.user32
            user32.keybd_event(vk, 0, 0, 0)
            user32.keybd_event(vk, 0, KEYEVENTF_KEYUP, 0)
            return True, "ok"

        if op == "text":
            text = str(payload.get("value", ""))
            if not text or len(text) > 512:
                return False, "Text must be 1-512 characters"
            if self.dry_run:
                self._log({"op": op, "length": len(text)})
                return True, "ok"
            user32 = ctypes.windll.user32
            for ch in text:
                code = ord(ch)
                if ch == "\n":
                    user32.keybd_event(0x0D, 0, 0, 0)
                    user32.keybd_event(0x0D, 0, KEYEVENTF_KEYUP, 0)
                else:
                    user32.keybd_event(0, code, KEYEVENTF_UNICODE, 0)
                    user32.keybd_event(0, code, KEYEVENTF_UNICODE | KEYEVENTF_KEYUP, 0)
            return True, "ok"

        if op == "combo":
            combo_name = str(payload.get("value", "")).strip().lower()
            combos: dict[str, list[int]] = {
                "copy": [0x11, ord("C")],
                "paste": [0x11, ord("V")],
                "undo": [0x11, ord("Z")],
                "select_all": [0x11, ord("A")],
                "desktop": [0x5B, ord("D")],
                "switch": [0x12, 0x09],
                "close": [0x12, 0x73],
            }
            keys = combos.get(combo_name)
            if not keys:
                return False, "Unsupported shortcut combo"
            if self.dry_run:
                self._log({"op": "combo", "value": combo_name, "vks": keys})
                return True, "ok"
            user32 = ctypes.windll.user32
            for vk in keys:
                user32.keybd_event(vk, 0, 0, 0)
            for vk in reversed(keys):
                user32.keybd_event(vk, 0, KEYEVENTF_KEYUP, 0)
            return True, "ok"

        return False, "Unsupported input operation"
