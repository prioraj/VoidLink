"""
Live Development Progress Window for MyPC Remote.
Reads .venv/progress.json using the structure:
    [percentage, "Current task", "Detailed status"]

Developed by PRxVoidBorn.
"""

from __future__ import annotations

import json
import sys
import tkinter as tk
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PROGRESS_FILE = ROOT / ".venv" / "progress.json"


def update_progress(pct: int, task: str, detail: str) -> None:
    PROGRESS_FILE.parent.mkdir(parents=True, exist_ok=True)
    clamped = max(0, min(100, int(pct)))
    PROGRESS_FILE.write_text(json.dumps([clamped, task, detail], indent=2), encoding="utf-8")


def main() -> None:
    root = tk.Tk()
    root.title("MyPC Remote — Live Build Progress")
    root.geometry("460x190")
    root.resizable(False, False)
    root.configure(bg="#000000")
    try:
        root.attributes("-topmost", True)
    except tk.TclError:
        pass

    # Match Windows 11 caption to AMOLED pitch black.
    if sys.platform == "win32":
        try:
            import ctypes
            hwnd = ctypes.windll.user32.GetParent(root.winfo_id()) or root.winfo_id()
            dark = ctypes.c_int(1)
            black = ctypes.c_int(0x00000000)
            white = ctypes.c_int(0x00F4F7F5)
            ctypes.windll.dwmapi.DwmSetWindowAttribute(hwnd, 20, ctypes.byref(dark), 4)
            ctypes.windll.dwmapi.DwmSetWindowAttribute(hwnd, 35, ctypes.byref(black), 4)
            ctypes.windll.dwmapi.DwmSetWindowAttribute(hwnd, 36, ctypes.byref(white), 4)
        except Exception:
            pass

    frame = tk.Frame(root, bg="#0a0c0e", highlightthickness=1, highlightbackground="#1f262b", padx=18, pady=16)
    frame.pack(fill="both", expand=True, padx=12, pady=12)

    header = tk.Frame(frame, bg="#0a0c0e")
    header.pack(fill="x")
    tk.Label(header, text="MyPC Remote · AGY Build", bg="#0a0c0e", fg="#f4f7f5", font=("Segoe UI", 12, "bold")).pack(side="left")
    pct_label = tk.Label(header, text="0%", bg="#0a0c0e", fg="#22c55e", font=("Segoe UI", 12, "bold"))
    pct_label.pack(side="right")

    bar_bg = tk.Canvas(frame, height=10, bg="#121619", highlightthickness=0)
    bar_bg.pack(fill="x", pady=(12, 12))
    bar_fill = bar_bg.create_rectangle(0, 0, 0, 10, fill="#22c55e", width=0)

    task_label = tk.Label(frame, text="Starting...", bg="#0a0c0e", fg="#f4f7f5", font=("Segoe UI", 10, "bold"), anchor="w", justify="left")
    task_label.pack(fill="x")
    detail_label = tk.Label(frame, text="Preparing workspace", bg="#0a0c0e", fg="#8e9a94", font=("Segoe UI", 9), anchor="w", justify="left", wraplength=400)
    detail_label.pack(fill="x", pady=(4, 0))

    tk.Label(frame, text="Developer: PRxVoidBorn", bg="#0a0c0e", fg="#475569", font=("Segoe UI", 8), anchor="e").pack(fill="x", side="bottom")

    def poll() -> None:
        try:
            if PROGRESS_FILE.exists():
                data = json.loads(PROGRESS_FILE.read_text(encoding="utf-8"))
                if isinstance(data, list) and len(data) >= 3:
                    pct = max(0, min(100, int(data[0])))
                    pct_label.config(text=f"{pct}%")
                    task_label.config(text=str(data[1]))
                    detail_label.config(text=str(data[2]))
                    width = max(1, bar_bg.winfo_width())
                    bar_bg.coords(bar_fill, 0, 0, int(width * pct / 100), 10)
        except Exception:
            pass
        root.after(400, poll)

    root.after(100, poll)
    root.mainloop()


if __name__ == "__main__":
    main()
