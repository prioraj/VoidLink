# Architecture & Protocol v2 — VoidLink

Owner / Developer: **PRxVoidBorn**

## Layout
- `main.py` — Fixed-size Windows Liquid Glass dashboard (`760×600`), DWM title-bar theme coloring, in-place Settings, system tray, QR pairing countdown, live monitoring & `--smoke` check.
- `host/config.py` — Atomic settings store, `Light`/`Dark`/`AMOLED` palettes, 7 accent colors, RFC1918 interface discovery & subnet check.
- `host/security.py` — Windows DPAPI wrapper, ECDSA P-256 TLS cert + ephemeral key loader, pairing manager, QR URI + Pillow renderer & Origin validator.
- `host/capture.py` — Single-thread DXGI (`dxcam` `target_fps=60` ring buffer) + OpenCV SIMD resize/JPEG pipeline (`mss`/Pillow fallback), adaptive quality & strided idle digest.
- `host/input_ctl.py` — Normalized-to-pixel Win32 mouse/keyboard/shortcut-combo controller with `dry_run` safety guard.
- `host/display.py` — Exact 220-byte Windows `DEVMODEW` monitor enumeration & rotation (`dry_run` in tests).
- `host/monitor.py` — Cached `psutil` metrics, AMD ADL2 (`atiadlxx.dll`) & optional `nvidia-smi` GPU probes, honest `"No sensor exposed"` status & cancellable delayed power scheduler.
- `host/files.py` — Strictly sandboxed shared-folder manager, 1 MiB chunked SHA-256 resumable transfers & folder ZIP streaming.
- `host/server.py` — `aiohttp` HTTPS + binary WebSocket server (Protocol `v2`).
- `web/` — Dependency-free Liquid Glass mobile controller (2-slot pipelined `createImageBitmap` + `<canvas>`, `object-fit: contain`, midpoint pinch-to-zoom, 2-finger scroll, auto-hide fullscreen bar, thumbnails & IndexedDB staging).
- `android/` — Native Android client (`MainActivity.java`, `ScanActivity.java` with Camera2 + ZXing, `TlsPin.java`).

## Binary WebSocket Frame Format (`WSS /v2/session`)
Each rendered frame is sent as a single binary WebSocket message with **zero Base64 overhead**:

```
[4 bytes uint32 big-endian header_len][UTF-8 JSON meta][raw JPEG bytes]
```

JSON meta fields: `seq`, `unchanged`, `w`, `h`, `cap_ms`, `enc_ms`, `host_ms`, `bytes`, `backend`, `res`, `preset`.
When unchanged, the host sends a compact JSON text message `{"op":"frame_unchanged", ...}` instead of image bytes.
