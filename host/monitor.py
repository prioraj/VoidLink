"""
Lightweight system monitoring, honest hardware temperature reading,
and safe cancellable power action scheduling.

Never fabricates sensor values — returns None / "No sensor exposed" when unavailable.
Automated tests run with dry_run=True so real power actions never execute.

Developed by PRxVoidBorn.
"""

from __future__ import annotations

import ctypes
import shutil
import subprocess
import sys
import threading
import time
from typing import Any

import psutil


class _ADLPMActivity(ctypes.Structure):
    _fields_ = [
        ("iSize", ctypes.c_int),
        ("iEngineClock", ctypes.c_int),
        ("iMemoryClock", ctypes.c_int),
        ("iVddc", ctypes.c_int),
        ("iActivityPercent", ctypes.c_int),
        ("iCurrentPerformanceLevel", ctypes.c_int),
        ("iCurrentBusSpeed", ctypes.c_int),
        ("iCurrentBusLanes", ctypes.c_int),
        ("iMaximumBusLanes", ctypes.c_int),
        ("iReserved", ctypes.c_int),
    ]


class _ADLTemperature(ctypes.Structure):
    _fields_ = [
        ("iSize", ctypes.c_int),
        ("iTemperature", ctypes.c_int),  # millidegrees C
    ]


class _ADLODNPerformanceStatus(ctypes.Structure):
    _fields_ = [
        ("iCoreClock", ctypes.c_int),
        ("iMemoryClock", ctypes.c_int),
        ("iDCEFClock", ctypes.c_int),
        ("iGFXClock", ctypes.c_int),
        ("iUVDClock", ctypes.c_int),
        ("iVCEClock", ctypes.c_int),
        ("iGPUActivityPercent", ctypes.c_int),
        ("iCurrentCorePerformanceLevel", ctypes.c_int),
        ("iCurrentMemoryPerformanceLevel", ctypes.c_int),
        ("iCurrentDCEFPerformanceLevel", ctypes.c_int),
        ("iCurrentGFXPerformanceLevel", ctypes.c_int),
        ("iUVDPerformanceLevel", ctypes.c_int),
        ("iVCEPerformanceLevel", ctypes.c_int),
        ("iCurrentBusSpeed", ctypes.c_int),
        ("iCurrentBusLanes", ctypes.c_int),
        ("iMaximumBusLanes", ctypes.c_int),
        ("iVDDC", ctypes.c_int),
        ("iVDDCI", ctypes.c_int),
    ]


class _ADLSingleSensorData(ctypes.Structure):
    _fields_ = [("supported", ctypes.c_int), ("value", ctypes.c_int)]


class _ADLPMLogDataOutput(ctypes.Structure):
    _fields_ = [("size", ctypes.c_int), ("sensors", _ADLSingleSensorData * 256)]


def _probe_amd_adl_gpu() -> dict[str, Any]:
    """Read real AMD Radeon GPU temp, utilization & VRAM directly from atiadlxx.dll (zero installs)."""
    empty = {"gpu_percent": None, "gpu_temp_c": None, "gpu_name": None, "gpu_vram_mb": None}
    if sys.platform != "win32":
        return empty
    try:
        adl = ctypes.CDLL("atiadlxx.dll")
    except OSError:
        return empty

    MALLOC_CB = ctypes.CFUNCTYPE(ctypes.c_void_p, ctypes.c_int)
    alloc_ref = MALLOC_CB(lambda size: ctypes.windll.kernel32.LocalAlloc(0x40, size))
    ctx = ctypes.c_void_p()
    try:
        if adl.ADL2_Main_Control_Create(alloc_ref, 1, ctypes.byref(ctx)) != 0:
            return empty

        gpu_pct: float | None = None
        gpu_temp: float | None = None
        num_adapters = ctypes.c_int(0)
        try:
            adl.ADL2_Adapter_NumberOfAdapters_Get(ctx, ctypes.byref(num_adapters))
        except Exception:
            num_adapters = ctypes.c_int(4)
        count = max(1, min(8, int(num_adapters.value)))

        # 1. RDNA / modern Radeon: ADL2_New_QueryPMLogData_Get
        # Sensor IDs: 8=TEMP_EDGE (°C), 27=TEMP_HOTSPOT (°C), 19=INFO_ACTIVITY_GFX (%)
        if hasattr(adl, "ADL2_New_QueryPMLogData_Get"):
            for idx in range(count):
                out = _ADLPMLogDataOutput()
                out.size = ctypes.sizeof(out)
                if adl.ADL2_New_QueryPMLogData_Get(ctx, idx, ctypes.byref(out)) == 0:
                    edge = out.sensors[8]
                    hotspot = out.sensors[27]
                    gfx = out.sensors[19]
                    if edge.supported and 5 <= edge.value <= 125:
                        gpu_temp = float(edge.value)
                    elif hotspot.supported and 5 <= hotspot.value <= 125:
                        gpu_temp = float(hotspot.value)
                    if gfx.supported and 0 <= gfx.value <= 100:
                        gpu_pct = float(gfx.value)
                    if gpu_temp is not None or gpu_pct is not None:
                        return {"gpu_percent": gpu_pct, "gpu_temp_c": gpu_temp, "gpu_name": "AMD Radeon", "gpu_vram_mb": None}

        # 2. Fallback: older AMD OverdriveN / Overdrive5
        for idx in range(count):
            if gpu_temp is None and hasattr(adl, "ADL2_OverdriveN_Temperature_Get"):
                raw_t = ctypes.c_int(0)
                if adl.ADL2_OverdriveN_Temperature_Get(ctx, idx, 1, ctypes.byref(raw_t)) == 0:
                    c_val = raw_t.value / 1000.0
                    if 5.0 < c_val < 125.0:
                        gpu_temp = round(c_val, 1)
            if gpu_temp is None and hasattr(adl, "ADL2_Overdrive5_Temperature_Get"):
                t_struct = _ADLTemperature()
                t_struct.iSize = ctypes.sizeof(_ADLTemperature)
                if adl.ADL2_Overdrive5_Temperature_Get(ctx, idx, 0, ctypes.byref(t_struct)) == 0:
                    c_val = t_struct.iTemperature / 1000.0
                    if 5.0 < c_val < 125.0:
                        gpu_temp = round(c_val, 1)
            if gpu_pct is None and hasattr(adl, "ADL2_OverdriveN_PerformanceStatus_Get"):
                perf = _ADLODNPerformanceStatus()
                if adl.ADL2_OverdriveN_PerformanceStatus_Get(ctx, idx, ctypes.byref(perf)) == 0:
                    if 0 <= perf.iGPUActivityPercent <= 100:
                        gpu_pct = float(perf.iGPUActivityPercent)
            if gpu_pct is None and hasattr(adl, "ADL2_Overdrive5_CurrentActivity_Get"):
                act = _ADLPMActivity()
                act.iSize = ctypes.sizeof(_ADLPMActivity)
                if adl.ADL2_Overdrive5_CurrentActivity_Get(ctx, idx, ctypes.byref(act)) == 0:
                    if 0 <= act.iActivityPercent <= 100:
                        gpu_pct = float(act.iActivityPercent)
            if gpu_temp is not None and gpu_pct is not None:
                break

        return {"gpu_percent": gpu_pct, "gpu_temp_c": gpu_temp, "gpu_name": "AMD Radeon" if (gpu_temp is not None or gpu_pct is not None) else None, "gpu_vram_mb": None}
    except Exception:
        return empty
    finally:
        try:
            adl.ADL2_Main_Control_Destroy(ctx)
        except Exception:
            pass


def _probe_nvidia_gpu() -> dict[str, Any]:
    """Query NVIDIA GPU utilization & temperature via nvidia-smi if present (fast, lightweight)."""
    smi = shutil.which("nvidia-smi")
    if not smi:
        return {"gpu_percent": None, "gpu_temp_c": None, "gpu_name": None}
    try:
        proc = subprocess.run(
            [smi, "--query-gpu=name,utilization.gpu,temperature.gpu", "--format=csv,noheader,nounits"],
            capture_output=True,
            text=True,
            timeout=1.5,
            creationflags=0x08000000 if sys.platform == "win32" else 0,  # CREATE_NO_WINDOW
        )
        if proc.returncode == 0 and proc.stdout.strip():
            parts = [p.strip() for p in proc.stdout.strip().splitlines()[0].split(",")]
            if len(parts) >= 3:
                return {
                    "gpu_name": parts[0],
                    "gpu_percent": float(parts[1]) if parts[1] not in ("N/A", "[N/A]", "") else None,
                    "gpu_temp_c": float(parts[2]) if parts[2] not in ("N/A", "[N/A]", "") else None,
                }
    except Exception:
        pass
    return {"gpu_percent": None, "gpu_temp_c": None, "gpu_name": None}


def _probe_gpu() -> dict[str, Any]:
    """Try NVIDIA nvidia-smi first, then AMD ADL (zero extra tools)."""
    nv = _probe_nvidia_gpu()
    if nv["gpu_percent"] is not None or nv["gpu_temp_c"] is not None:
        return nv
    return _probe_amd_adl_gpu()


def _probe_cpu_temp() -> float | None:
    """Check psutil sensor APIs if exposed; never invent or estimate readings."""
    fn = getattr(psutil, "sensors_temperatures", None)
    if callable(fn):
        try:
            temps = fn() or {}
            for key in ("coretemp", "k10temp", "zenpower", "cpu_thermal", "acpitz"):
                entries = temps.get(key)
                if entries:
                    vals = [e.current for e in entries if e.current is not None and 0 < e.current < 130]
                    if vals:
                        return round(sum(vals) / len(vals), 1)
        except Exception:
            pass
    return None


class SystemMonitor:
    """Caches lightweight metrics so frequent polling stays low-CPU."""

    def __init__(self, cache_seconds: float = 1.5) -> None:
        self.cache_seconds = cache_seconds
        self._lock = threading.Lock()
        self._last_ts = 0.0
        self._last_net = psutil.net_io_counters()
        self._last_net_ts = time.monotonic()
        self._cached: dict[str, Any] = {}
        self._gpu_last_ts = 0.0
        self._gpu_cache: dict[str, Any] = {"gpu_percent": None, "gpu_temp_c": None, "gpu_name": None}
        # Prime cpu_percent once
        try:
            psutil.cpu_percent(interval=None)
        except Exception:
            pass

    def snapshot(self) -> dict[str, Any]:
        now = time.monotonic()
        with self._lock:
            if self._cached and (now - self._last_ts) < self.cache_seconds:
                return dict(self._cached)

            cpu_pct = round(psutil.cpu_percent(interval=None), 1)
            mem = psutil.virtual_memory()
            disk = psutil.disk_usage("C:\\" if sys.platform == "win32" else "/")
            net = psutil.net_io_counters()
            dt = max(0.1, now - self._last_net_ts)
            rx_kbps = round(max(0, net.bytes_recv - self._last_net.bytes_recv) / 1024.0 / dt, 1)
            tx_kbps = round(max(0, net.bytes_sent - self._last_net.bytes_sent) / 1024.0 / dt, 1)
            self._last_net = net
            self._last_net_ts = now

            if (now - self._gpu_last_ts) >= 3.0:
                self._gpu_cache = _probe_gpu()
                self._gpu_last_ts = now

            cpu_temp = _probe_cpu_temp()
            data = {
                "cpu_percent": cpu_pct,
                "cpu_cores": psutil.cpu_count(logical=True) or 1,
                "cpu_temp_c": cpu_temp,
                "cpu_temp_status": f"{cpu_temp:.0f}°C" if cpu_temp is not None else "No sensor exposed",
                "ram_percent": round(mem.percent, 1),
                "ram_used_gb": round(mem.used / (1024**3), 2),
                "ram_total_gb": round(mem.total / (1024**3), 2),
                "disk_percent": round(disk.percent, 1),
                "disk_free_gb": round(disk.free / (1024**3), 1),
                "gpu_name": self._gpu_cache.get("gpu_name"),
                "gpu_percent": self._gpu_cache.get("gpu_percent"),
                "gpu_temp_c": self._gpu_cache.get("gpu_temp_c"),
                "gpu_temp_status": (
                    f"{self._gpu_cache['gpu_temp_c']:.0f}°C"
                    if self._gpu_cache.get("gpu_temp_c") is not None
                    else "No sensor exposed"
                ),
                "net_rx_kbps": rx_kbps,
                "net_tx_kbps": tx_kbps,
                "net_rx_mbs": round(rx_kbps / 1024.0, 2),
                "net_tx_mbs": round(tx_kbps / 1024.0, 2),
                "uptime_sec": int(max(0, time.time() - psutil.boot_time())),
                "uptime_hours": round(max(0, time.time() - psutil.boot_time()) / 3600.0, 1),
            }
            self._cached = data
            self._last_ts = now
            return dict(data)

    def top_processes(self, limit: int = 20) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for proc in psutil.process_iter(["pid", "name", "memory_info"]):
            try:
                info = proc.info
                mem_info = info.get("memory_info")
                rss_mb = round((mem_info.rss / (1024 * 1024)) if mem_info else 0.0, 1)
                rows.append({"pid": int(info["pid"]), "name": str(info.get("name") or ""), "ram_mb": rss_mb})
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
        rows.sort(key=lambda item: item["ram_mb"], reverse=True)
        return rows[: max(1, min(50, limit))]


class PowerScheduler:
    """Cancellable delayed power actions with explicit confirm & dry_run guard."""

    ALLOWED_ACTIONS = ("shutdown", "restart", "sleep", "lock")

    def __init__(self, dry_run: bool = False) -> None:
        self.dry_run = dry_run
        self._lock = threading.Lock()
        self._action: str | None = None
        self._trigger_at: float = 0.0
        self._timer: threading.Timer | None = None
        self.executed_actions: list[str] = []

    def status(self) -> dict[str, Any]:
        with self._lock:
            if not self._action:
                return {"scheduled": False, "action": None, "remaining_sec": 0}
            rem = max(0, int(self._trigger_at - time.time()))
            return {"scheduled": True, "action": self._action, "remaining_sec": rem}

    def schedule(self, action: str, confirm: str, delay_sec: int = 30) -> tuple[bool, str]:
        if action == "cancel":
            cancelled = self.cancel()
            return True, "Cancelled scheduled power action." if cancelled else "No action was scheduled."
        if action not in self.ALLOWED_ACTIONS:
            return False, "Unsupported power action."
        if confirm != action:
            return False, f"Confirmation must match '{action}'."
        safe_delay = max(5, min(3600, int(delay_sec)))
        with self._lock:
            self._cancel_locked()
            self._action = action
            self._trigger_at = time.time() + safe_delay
            self._timer = threading.Timer(safe_delay, self._execute, args=(action,))
            self._timer.daemon = True
            self._timer.start()
        return True, f"Scheduled {action} in {safe_delay}s."

    def cancel(self) -> bool:
        with self._lock:
            return self._cancel_locked()

    def _cancel_locked(self) -> bool:
        had = self._action is not None
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
        self._action = None
        self._trigger_at = 0.0
        return had

    def _execute(self, action: str) -> None:
        with self._lock:
            if self._action != action:
                return
            self._action = None
            self._trigger_at = 0.0
            self._timer = None
        if self.dry_run:
            self.executed_actions.append(action)
            return
        if sys.platform != "win32":
            return
        if action == "shutdown":
            subprocess.Popen(["shutdown", "/s", "/t", "0"])
        elif action == "restart":
            subprocess.Popen(["shutdown", "/r", "/t", "0"])
        elif action == "lock":
            import ctypes
            ctypes.windll.user32.LockWorkStation()
        elif action == "sleep":
            subprocess.Popen(["rundll32.exe", "powrprof.dll,SetSuspendState", "0,1,0"])
