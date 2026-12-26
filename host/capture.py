"""
High-FPS Desktop capture and JPEG encoding pipeline with stage profiling.
Backends:
1. Synthetic frame generator (used by automated tests — zero personal screen capture)
2. DXGI Desktop Duplication via dxcam (target_fps=60 ring buffer, BGR native) + OpenCV SIMD resize/JPEG
3. Fast MSS fallback + OpenCV SIMD resize/JPEG (Pillow fallback if cv2 missing)

Developed by PRxVoidBorn.
"""

from __future__ import annotations

import hashlib
import io
import math
import time
from dataclasses import dataclass
from typing import Any

from PIL import Image, ImageDraw

try:
    import cv2  # type: ignore
    import numpy as np  # type: ignore
    _HAS_CV2 = True
except Exception:
    cv2 = None
    np = None
    _HAS_CV2 = False

RESOLUTION_SHORT_EDGES: dict[str, int | None] = {
    "720p": 720,
    "900p": 900,
    "1080p": 1080,
    "1440p": 1440,
    "native": None,
}

QUALITY_PRESETS: dict[str, dict[str, Any]] = {
    "Performance": {"jpeg_quality": 52, "max_fps": 60, "scale_bias": 0.82, "subsampling": 2},
    "Balanced": {"jpeg_quality": 64, "max_fps": 60, "scale_bias": 0.94, "subsampling": 2},
    "Sharp": {"jpeg_quality": 82, "max_fps": 60, "scale_bias": 1.0, "subsampling": 0},
    "Preview": {"jpeg_quality": 48, "max_fps": 4, "scale_bias": 0.65, "subsampling": 2},
}


@dataclass
class EncodedFrame:
    unchanged: bool
    data: bytes
    width: int
    height: int
    capture_ms: float
    encode_ms: float
    backend: str
    resolution: str
    preset: str
    digest: str


def compute_target_size(src_w: int, src_h: int, resolution: str, scale_bias: float = 1.0, adaptive_factor: float = 1.0) -> tuple[int, int]:
    """Scale preserving aspect ratio based on the requested short edge."""
    short_target = RESOLUTION_SHORT_EDGES.get(resolution, 720)
    src_short = min(src_w, src_h)
    ratio = 1.0
    if short_target is not None and src_short > short_target:
        ratio = short_target / float(src_short)
    ratio *= max(0.45, min(1.0, scale_bias * adaptive_factor))
    tw = max(160, int(round(src_w * ratio / 2.0)) * 2)
    th = max(120, int(round(src_h * ratio / 2.0)) * 2)
    return min(tw, src_w), min(th, src_h)


def _generate_synthetic_frame(width: int, height: int, tick: int) -> Image.Image:
    """Create a lightweight animated synthetic frame for safe testing."""
    img = Image.new("RGB", (width, height), (10, 14, 18))
    draw = ImageDraw.Draw(img)
    step = max(32, width // 16)
    for x in range(0, width, step):
        draw.line([(x, 0), (x, height)], fill=(22, 30, 36), width=1)
    for y in range(0, height, step):
        draw.line([(0, y), (width, y)], fill=(22, 30, 36), width=1)
    cx = int(width * (0.5 + 0.34 * math.sin(tick * 0.17)))
    cy = int(height * (0.5 + 0.28 * math.cos(tick * 0.11)))
    r = max(18, min(width, height) // 16)
    draw.ellipse([cx - r, cy - r, cx + r, cy + r], fill=(34, 197, 94), outline=(74, 222, 128), width=3)
    draw.rectangle([16, 16, 260, 60], fill=(16, 22, 27), outline=(34, 197, 94), width=1)
    draw.text((28, 28), f"SYNTHETIC TEST FRAME #{tick}", fill=(244, 247, 245))
    return img


class CaptureEngine:
    """
    Per-session capture engine.
    IMPORTANT: Call capture_encoded() / reset_display() / close() on the SAME dedicated
    worker thread (ThreadPoolExecutor(max_workers=1)) so Windows DXGI/COM affinity stays valid.
    """

    def __init__(self, synthetic: bool = False, synthetic_size: tuple[int, int] = (1280, 720), prefer_dxgi: bool = True) -> None:
        self.synthetic = synthetic
        self.synthetic_size = synthetic_size
        self.prefer_dxgi = prefer_dxgi
        self._tick = 0
        self._last_digest: str | None = None
        self._adaptive_factor = 1.0
        self._adaptive_quality_offset = 0
        self._slow_streak = 0
        self._fast_streak = 0
        self._mss = None
        self._dxcam = None
        self._dxgi_attempted = False
        self._dxgi_started = False
        self._backend = "synthetic" if synthetic else "mss"
        self.last_error = ""
        self._monitor_index = 1
        self._static_synthetic = False
        self._jpeg_buf = io.BytesIO()

    def _init_dxgi_on_worker(self) -> None:
        """Initialize DXGI Desktop Duplication lazily inside the capture worker thread."""
        if self._dxgi_attempted or self.synthetic or not self.prefer_dxgi:
            return
        self._dxgi_attempted = True
        try:
            import comtypes  # type: ignore
            try:
                comtypes.CoInitialize()
            except Exception:
                pass
            import dxcam  # type: ignore

            output_idx = max(0, self._monitor_index - 1)
            color = "BGR" if _HAS_CV2 else "RGB"
            cam = dxcam.create(output_idx=output_idx, output_color=color)
            if cam is not None:
                cam.start(target_fps=60, video_mode=True)
                self._dxcam = cam
                self._dxgi_started = True
                self._backend = "dxgi+cv2" if _HAS_CV2 else "dxgi"
                self.last_error = ""
        except Exception as exc:
            self.last_error = f"{type(exc).__name__}: {exc}"
            self._stop_dxgi()
            self._backend = "mss+cv2" if _HAS_CV2 else "mss"

    def _stop_dxgi(self) -> None:
        if self._dxcam is not None:
            if self._dxgi_started:
                try:
                    self._dxcam.stop()
                except Exception:
                    pass
            try:
                del self._dxcam
            except Exception:
                pass
            self._dxcam = None
        self._dxgi_started = False

    @property
    def backend_name(self) -> str:
        return self._backend

    def set_monitor(self, index: int) -> None:
        self._monitor_index = max(1, int(index))
        self.reset_display()

    def set_synthetic_static(self, static: bool) -> None:
        self._static_synthetic = bool(static)

    def reset_idle_cache(self) -> None:
        self._last_digest = None

    def reset_display(self) -> None:
        """Close cached capture handles so new rotated monitor dimensions are re-queried."""
        self._last_digest = None
        if self._mss is not None:
            try:
                self._mss.close()
            except Exception:
                pass
            self._mss = None
        self._stop_dxgi()
        self._dxgi_attempted = False
        self._backend = "synthetic" if self.synthetic else ("mss+cv2" if _HAS_CV2 else "mss")

    def record_client_rtt(self, total_frame_ms: float) -> None:
        """Adjust adaptive scale & JPEG quality smoothly based on measured delivery time."""
        if total_frame_ms > 70.0:
            self._slow_streak += 1
            self._fast_streak = 0
            if self._slow_streak >= 3:
                self._adaptive_quality_offset = max(-14, self._adaptive_quality_offset - 5)
                if self._adaptive_quality_offset <= -10:
                    self._adaptive_factor = max(0.7, self._adaptive_factor - 0.08)
                self._slow_streak = 0
        elif total_frame_ms < 28.0:
            self._fast_streak += 1
            self._slow_streak = 0
            if self._fast_streak >= 6:
                if self._adaptive_quality_offset < 0:
                    self._adaptive_quality_offset = min(0, self._adaptive_quality_offset + 5)
                else:
                    self._adaptive_factor = min(1.0, self._adaptive_factor + 0.05)
                self._fast_streak = 0

    def _grab_bgr_or_pil(self) -> tuple[Any, bool]:
        """Returns (frame, is_bgr_ndarray)."""
        if self.synthetic:
            if not self._static_synthetic:
                self._tick += 1
            return _generate_synthetic_frame(self.synthetic_size[0], self.synthetic_size[1], self._tick), False

        if not self._dxgi_attempted and self.prefer_dxgi:
            self._init_dxgi_on_worker()

        if self._dxcam is not None:
            try:
                frame = self._dxcam.get_latest_frame()
                if frame is not None:
                    return frame, _HAS_CV2
            except Exception as exc:
                self.last_error = f"{type(exc).__name__}: {exc}"
                self._stop_dxgi()
                self._backend = "mss+cv2" if _HAS_CV2 else "mss"

        import mss  # type: ignore

        if self._mss is None:
            self._mss = mss.mss()
        monitors = self._mss.monitors
        idx = self._monitor_index if 1 <= self._monitor_index < len(monitors) else 1
        shot = self._mss.grab(monitors[idx])
        if _HAS_CV2:
            # mss raw buffer is BGRA — drop alpha in zero-copy slice for fast OpenCV resize + JPEG!
            arr = np.frombuffer(shot.bgra, dtype=np.uint8).reshape((shot.height, shot.width, 4))[:, :, :3]
            return arr, True
        return Image.frombytes("RGB", shot.size, shot.rgb), False

    def capture_encoded(
        self,
        resolution: str = "720p",
        preset: str = "Balanced",
        force: bool = False,
        adaptive: bool = True,
    ) -> EncodedFrame:
        res_key = resolution if resolution in RESOLUTION_SHORT_EDGES else "720p"
        preset_key = preset if preset in QUALITY_PRESETS else "Balanced"
        cfg = QUALITY_PRESETS[preset_key]

        t0 = time.perf_counter()
        raw, is_bgr = self._grab_bgr_or_pil()
        t1 = time.perf_counter()
        capture_ms = (t1 - t0) * 1000.0

        q_offset = self._adaptive_quality_offset if (adaptive and preset_key != "Preview") else 0
        quality = max(42, min(92, int(cfg["jpeg_quality"]) + q_offset))
        factor = self._adaptive_factor if adaptive else 1.0

        if is_bgr and _HAS_CV2:
            sh, sw = raw.shape[:2]
            # Fast tiny-grid digest (zero resize overhead — strided numpy slice!)
            digest = hashlib.blake2b(raw[::40, ::40].tobytes(), digest_size=12).hexdigest()
            if not force and digest == self._last_digest:
                return EncodedFrame(True, b"", 0, 0, round(capture_ms, 2), 0.0, self._backend, res_key, preset_key, digest)

            tw, th = compute_target_size(sw, sh, res_key, cfg["scale_bias"], factor)
            t2 = time.perf_counter()
            if tw != sw or th != sh:
                raw = cv2.resize(raw, (tw, th), interpolation=cv2.INTER_LINEAR)
            ok, encoded = cv2.imencode(".jpg", raw, [int(cv2.IMWRITE_JPEG_QUALITY), quality])
            t3 = time.perf_counter()
            data = encoded.tobytes() if ok else b""
            self._last_digest = digest
            return EncodedFrame(
                unchanged=False,
                data=data,
                width=tw,
                height=th,
                capture_ms=round(capture_ms, 2),
                encode_ms=round((t3 - t2) * 1000.0, 2),
                backend=self._backend,
                resolution=res_key,
                preset=preset_key,
                digest=digest,
            )

        # Pillow path (synthetic tests or fallback without OpenCV)
        img: Image.Image = raw if isinstance(raw, Image.Image) else Image.fromarray(raw, mode="RGB")
        thumb = img.resize((64, 36), Image.Resampling.NEAREST)
        digest = hashlib.blake2b(thumb.tobytes(), digest_size=12).hexdigest()
        if not force and digest == self._last_digest:
            return EncodedFrame(True, b"", 0, 0, round(capture_ms, 2), 0.0, self._backend, res_key, preset_key, digest)

        tw, th = compute_target_size(img.width, img.height, res_key, cfg["scale_bias"], factor)
        if tw != img.width or th != img.height:
            img = img.resize((tw, th), Image.Resampling.BILINEAR)

        t2 = time.perf_counter()
        self._jpeg_buf.seek(0)
        self._jpeg_buf.truncate(0)
        img.save(self._jpeg_buf, format="JPEG", quality=quality, subsampling=int(cfg["subsampling"]), optimize=False)
        t3 = time.perf_counter()
        data = self._jpeg_buf.getvalue()
        self._last_digest = digest

        return EncodedFrame(
            unchanged=False,
            data=data,
            width=tw,
            height=th,
            capture_ms=round(capture_ms, 2),
            encode_ms=round((t3 - t2) * 1000.0, 2),
            backend=self._backend,
            resolution=res_key,
            preset=preset_key,
            digest=digest,
        )

    def close(self) -> None:
        self.reset_display()
