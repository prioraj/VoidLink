# VoidLink

**v0.4 · Windows x64 & Android · LAN-Only Remote Desktop, System Monitor & File Transfer**

Created by **PRxVoidBorn**

A private, lightweight, account-free remote desktop controller and file manager for Windows and Android over your local Wi-Fi/Ethernet network. Zero cloud relays, zero subscriptions.

## Screenshots

| Home (AMOLED) | Files (AMOLED) |
| :---: | :---: |
| <img src="docs/screenshots/home-amoled.png" alt="VoidLink Home view in AMOLED theme" width="280" /> | <img src="docs/screenshots/files-amoled.png" alt="VoidLink Files view in AMOLED theme" width="280" /> |
| **System & Profiler (AMOLED)** | **Settings & Rotation (Dark)** |
| <img src="docs/screenshots/system-amoled.png" alt="VoidLink System view with expanded stream profiler" width="280" /> | <img src="docs/screenshots/settings-dark.png" alt="VoidLink Settings view in Dark theme" width="280" /> |

> *All screenshots are rendered with synthetic demo data — no personal desktop content, files, or LAN addresses are included.*

## Highlights

- **Fast DXGI + OpenCV streaming** — GPU Desktop Duplication (`dxcam`, `target_fps=60` ring buffer) with OpenCV SIMD resize & JPEG encoding, automatic `mss` fallback, and zero-Base64 binary WebSocket frames decoded via `createImageBitmap()`. Measured **40–48 FPS** live over home Wi-Fi (`1.15 ms` capture, `6.25 ms` total host time on RX 5600 XT).
- **Sensor-wise fullscreen rotation** — Android `OrientationEventListener` + `SCREEN_ORIENTATION_FULL_SENSOR` syncs both phone fullscreen and Windows display orientation even when phone Auto-rotate is **OFF**, and automatically restores the PC on exit or disconnect.
- **Native Android app** — Camera2 + offline ZXing QR scanner, strict SHA-256 TLS certificate pinning, `ACTION_CREATE_DOCUMENT` save picker, high-refresh-rate display request, and screenshot/scrcpy-friendly (no `FLAG_SECURE`).
- **Secure LAN-only architecture** — ECDSA P-256 TLS 1.2+, Windows DPAPI-encrypted private key & device registry, single-use 2-minute expiring pairing codes with brute-force lockout, exact `Origin` checks, subnet enforcement, and instant device revocation.
- **Sandboxed file manager & transfers** — Single authorized shared folder, traversal & Windows reserved-name blocking, chunked 1 MiB SHA-256 resumable uploads/downloads, inline image thumbnails, and streamed folder ZIP downloads.
- **Clean Liquid Glass UI** — `Light`, `Dark`, and pitch-black `AMOLED` modes with 7 accent colors, matching Windows 11 DWM title bar, system tray icon, auto-hiding fullscreen bar, two-finger vertical scrolling, and gentle auto-reconnect.
- **Honest system monitoring** — Live CPU, RAM, disk, uptime, network, processes, and AMD ADL2 / NVIDIA GPU usage & temperature. Reports `"No sensor exposed"` when hardware doesn't expose a reading.

## Project Structure

| Path | Description |
| --- | --- |
| `main.py` | Windows dashboard, DWM caption theming, system tray & offline `--smoke` check |
| `host/capture.py` | DXGI (`dxcam`) + OpenCV SIMD capture & encoding pipeline (`mss`/Pillow fallback) |
| `host/server.py` | HTTPS + binary WebSocket server (Protocol `v2`) |
| `host/security.py` | DPAPI, ECDSA TLS certs, pairing codes, QR generator & origin validation |
| `host/files.py` | Sandboxed shared folder, chunked SHA-256 transfers & folder ZIP streaming |
| `host/display.py` | 220-byte Windows `DEVMODEW` display enumeration & rotation |
| `host/input_ctl.py` | Pointer, keyboard, and shortcut combo controller (`dry_run` safe in tests) |
| `host/monitor.py` | `psutil`, AMD ADL2 / `nvidia-smi` sensors & cancellable power scheduler |
| `web/` | Mobile controller UI (`index.html`, `style.css`, `controller.js`, `transfers.js`) |
| `android/` | Native Android client (`MainActivity.java`, `ScanActivity.java`, `TlsPin.java`) |
| `scripts/` | Build scripts for Windows EXE (PyInstaller) and signed Android APK |
| `tests/` | Python `unittest` suite & Node JS math/syntax checks |

## Run From Source (Windows x64)

```powershell
python -m venv .venv
.venv\Scripts\python.exe -m pip install aiohttp cryptography Pillow psutil qrcode mss dxcam opencv-python-headless pystray
.venv\Scripts\python.exe main.py
```

Default port is TCP **`8444`** (private LAN only). Do **not** forward this port on your router.

## Tests

```powershell
.venv\Scripts\python.exe -m unittest discover -s tests -v
.venv\Scripts\python.exe main.py --smoke
node --check web\controller.js
node --check web\transfers.js
node tests\test_pinch.js
```

## Notes

- Off-site / mobile-data access (e.g., self-hosted WireGuard) is deferred and disabled by default.
- No open-source license has been selected yet. All rights reserved by **PRxVoidBorn**.
- See [SECURITY.md](SECURITY.md) and [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) for details.
