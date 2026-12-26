"""
MyPC Remote HTTPS + Binary WebSocket Server (Protocol v2).
Features:
- Strict LAN-only subnet check & exact Origin enforcement
- ECDSA P-256 TLS 1.2+ with DPAPI-protected key material
- Single-use 2-minute expiring pairing codes & device revocation
- Zero-Base64 binary WebSocket frame channel with live stage timing telemetry
- Chunked SHA-256 resumable file transfers (1 MiB chunks, zero full-file buffering)
- Safe input, display rotation, monitoring & cancellable power actions

Developed by PRxVoidBorn.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import json
import struct
import time
import zipfile
import sys
from pathlib import Path
from typing import Any, Callable

from aiohttp import WSMsgType, web

from . import APP_AUTHOR, APP_NAME, DEFAULT_PORT, PROTOCOL_VERSION, WINDOWS_VERSION
from .capture import QUALITY_PRESETS, RESOLUTION_SHORT_EDGES, CaptureEngine
from .config import is_same_subnet_or_loopback
from .display import DisplayManager, list_displays
from .files import FileConflictError, FileSecurityError, SharedFileManager
from .input_ctl import InputController
from .monitor import PowerScheduler, SystemMonitor
from .security import (
    SESSION_COOKIE_NAME,
    PairingManager,
    build_ssl_context,
    ensure_tls_certificate,
    extract_bearer_or_cookie,
    is_origin_allowed,
)

if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
    WEB_DIR = Path(sys._MEIPASS) / "web"  # type: ignore[attr-defined]
else:
    WEB_DIR = Path(__file__).resolve().parent.parent / "web"

SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
    "Content-Security-Policy": (
        "default-src 'self'; "
        "script-src 'self'; "
        "style-src 'self' 'unsafe-inline'; "
        "img-src 'self' blob: data:; "
        "media-src 'self' blob:; "
        "connect-src 'self' wss: https:; "
        "frame-ancestors 'none'; "
        "base-uri 'none';"
    ),
}


def pack_binary_frame(meta: dict[str, Any], jpeg_bytes: bytes) -> bytes:
    """Pack [4-byte BE header length][JSON header][raw JPEG bytes] — zero Base64 overhead."""
    header = json.dumps(meta, separators=(",", ":")).encode("utf-8")
    return struct.pack(">I", len(header)) + header + jpeg_bytes


class RemoteHostServer:
    """Encapsulates the aiohttp HTTPS server lifecycle and active device sessions."""

    def __init__(
        self,
        data_dir: Path,
        shared_folder: Path,
        bind_ip: str = "127.0.0.1",
        netmask: str = "255.255.255.0",
        port: int = DEFAULT_PORT,
        synthetic: bool = False,
        dry_run: bool = False,
        on_event: Callable[[str, Any], None] | None = None,
    ) -> None:
        self.data_dir = Path(data_dir)
        self.bind_ip = bind_ip
        self.netmask = netmask
        self.port = int(port)
        self.synthetic = synthetic
        self.dry_run = dry_run or synthetic
        self.on_event = on_event

        self.expected_origin = f"https://{self.bind_ip}:{self.port}"
        self.pairing = PairingManager(self.data_dir, use_dpapi=not synthetic)
        self.files = SharedFileManager(shared_folder)
        self.monitor = SystemMonitor()
        self.power = PowerScheduler(dry_run=self.dry_run)
        self.input_ctl = InputController(dry_run=self.dry_run)
        self.display_mgr = DisplayManager(dry_run=self.dry_run)

        self.tls_info = ensure_tls_certificate(self.data_dir, bind_ip=self.bind_ip)
        self._active_sockets: dict[str, web.WebSocketResponse] = {}
        self._rotation_owner: str | None = None
        self._runner: web.AppRunner | None = None
        self._site: web.TCPSite | None = None
        self._running = False
        self.actual_port = self.port

    def _emit(self, kind: str, payload: Any = None) -> None:
        if self.on_event:
            try:
                self.on_event(kind, payload)
            except Exception:
                pass

    @property
    def is_running(self) -> bool:
        return self._running

    @property
    def origin(self) -> str:
        return f"https://{self.bind_ip}:{self.actual_port}"

    def active_device_ids(self) -> list[str]:
        return list(self._active_sockets.keys())

    async def revoke_device(self, device_id: str) -> bool:
        removed = self.pairing.revoke_device(device_id)
        ws = self._active_sockets.pop(device_id, None)
        if ws is not None and not ws.closed:
            await ws.close(code=4001, message=b"Device revoked")
        if self._rotation_owner == device_id:
            self._rotation_owner = None
        if removed:
            self._emit("devices_changed", self.pairing.list_devices())
        return removed

    def build_app(self) -> web.Application:
        @web.middleware
        async def guard_middleware(request: web.Request, handler):
            peer = request.remote or ""
            if peer and not is_same_subnet_or_loopback(peer, self.bind_ip, self.netmask):
                return web.json_response({"error": "Access restricted to home private subnet."}, status=403)
            resp = await handler(request)
            for k, v in SECURITY_HEADERS.items():
                resp.headers.setdefault(k, v)
            return resp

        app = web.Application(middlewares=[guard_middleware], client_max_size=2 * 1024 * 1024)
        app.router.add_get("/", self._handle_static("index.html", "text/html; charset=utf-8"))
        app.router.add_get("/style.css", self._handle_static("style.css", "text/css; charset=utf-8"))
        app.router.add_get("/controller.js", self._handle_static("controller.js", "application/javascript; charset=utf-8"))
        app.router.add_get("/transfers.js", self._handle_static("transfers.js", "application/javascript; charset=utf-8"))
        app.router.add_get("/manifest.json", self._handle_static("manifest.json", "application/manifest+json"))

        app.router.add_get("/v2/info", self._handle_info)
        app.router.add_post("/v2/pair", self._handle_pair)
        app.router.add_get("/v2/session", self._handle_ws)
        app.router.add_post("/v2/system", self._handle_system)
        app.router.add_post("/v2/processes", self._handle_processes)
        app.router.add_post("/v2/power", self._handle_power)
        app.router.add_post("/v2/rotate", self._handle_rotate)
        app.router.add_post("/v2/file", self._handle_file)
        app.router.add_get("/v2/file/preview", self._handle_file_preview)
        app.router.add_get("/v2/file/zip", self._handle_file_zip)
        return app

    def _handle_static(self, filename: str, content_type: str):
        async def handler(_request: web.Request) -> web.Response:
            target = WEB_DIR / filename
            if not target.exists():
                return web.Response(status=404, text="Not found")
            return web.Response(body=target.read_bytes(), content_type=content_type.split(";")[0], charset="utf-8")

        return handler

    def _check_origin(self, request: web.Request) -> bool:
        return is_origin_allowed(request.headers.get("Origin"), self.origin)

    def _auth_device(self, request: web.Request) -> dict[str, Any] | None:
        token = extract_bearer_or_cookie(request.headers, request.cookies)
        return self.pairing.verify_token(token)

    async def _handle_info(self, request: web.Request) -> web.Response:
        device = self._auth_device(request)
        return web.json_response(
            {
                "app": APP_NAME,
                "author": APP_AUTHOR,
                "windows_version": WINDOWS_VERSION,
                "protocol": PROTOCOL_VERSION,
                "lan_only": True,
                "vpn_enabled": False,
                "paired": device is not None,
                "device_name": device["name"] if device else None,
                "fingerprint": self.tls_info["fingerprint_display"],
                "resolutions": list(RESOLUTION_SHORT_EDGES.keys()),
                "presets": list(QUALITY_PRESETS.keys()),
                "rotation_angle": self.display_mgr.current_angle,
            }
        )

    async def _handle_pair(self, request: web.Request) -> web.Response:
        if not self._check_origin(request):
            return web.json_response({"error": "Invalid origin."}, status=403)
        try:
            body = await request.json()
            code = str(body.get("code", ""))
            name = str(body.get("device_name", "Mobile device"))
        except Exception:
            code = (await request.text()).strip()
            name = "Mobile device"

        ok, token_or_err, meta = self.pairing.redeem_code(code, name)
        if not ok or meta is None:
            return web.json_response({"error": token_or_err}, status=401)

        resp = web.json_response(
            {
                "paired": True,
                "device_id": meta["device_id"],
                "name": meta["name"],
                "token": token_or_err,  # Native Android stores in Keystore; web uses HttpOnly cookie.
                "fingerprint": self.tls_info["fingerprint_sha256"],
            }
        )
        resp.set_cookie(
            SESSION_COOKIE_NAME,
            token_or_err,
            httponly=True,
            secure=True,
            samesite="Strict",
            max_age=90 * 24 * 3600,
            path="/",
        )
        self._emit("devices_changed", self.pairing.list_devices())
        return resp

    async def _handle_ws(self, request: web.Request) -> web.StreamResponse:
        if not self._check_origin(request):
            return web.json_response({"error": "Invalid WebSocket origin."}, status=403)
        device = self._auth_device(request)
        if not device:
            return web.json_response({"error": "Authentication required."}, status=401)

        ws = web.WebSocketResponse(heartbeat=20.0, max_msg_size=1024 * 1024)
        await ws.prepare(request)

        device_id = device["device_id"]
        old = self._active_sockets.get(device_id)
        if old is not None and not old.closed:
            await old.close(code=4000, message=b"Replaced by newer connection")
        self._active_sockets[device_id] = ws
        self._emit("connection", {"device_id": device_id, "name": device["name"], "online": True})

        displays = await asyncio.to_thread(list_displays, self.synthetic)
        # Single dedicated thread keeps DXGI/COM affinity valid for dxcam!
        capture_pool = concurrent.futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix="mypc-cap")
        loop = asyncio.get_running_loop()
        engine = CaptureEngine(synthetic=self.synthetic, prefer_dxgi=not self.synthetic)
        active_monitor = 1
        seq = 0
        frame_busy = False

        hello = {
            "op": "hello",
            "protocol": PROTOCOL_VERSION,
            "app": APP_NAME,
            "author": APP_AUTHOR,
            "device_id": device_id,
            "device_name": device["name"],
            "displays": displays,
            "resolutions": list(RESOLUTION_SHORT_EDGES.keys()),
            "presets": list(QUALITY_PRESETS.keys()),
            "capture_backend": engine.backend_name,
            "rotation_angle": self.display_mgr.current_angle,
            "binary_frames": True,
            "lan_only": True,
            "vpn_enabled": False,
        }
        await ws.send_json(hello)

        try:
            async for msg in ws:
                if msg.type != WSMsgType.TEXT:
                    continue
                try:
                    payload = json.loads(msg.data)
                except json.JSONDecodeError:
                    await ws.send_json({"op": "error", "message": "Invalid JSON."})
                    continue

                op = str(payload.get("op", ""))
                if op == "ping":
                    await ws.send_json({"op": "pong", "value": payload.get("value"), "ts": time.time()})
                    continue

                if op == "revoke":
                    await self.revoke_device(device_id)
                    break

                if op == "monitor":
                    idx = int(payload.get("index", 1))
                    if 1 <= idx <= len(displays):
                        active_monitor = idx
                        engine.set_monitor(idx)
                    await ws.send_json({"op": "monitor_set", "index": active_monitor})
                    continue

                if op == "frame":
                    if frame_busy:
                        continue
                    frame_busy = True
                    try:
                        seq += 1
                        res = str(payload.get("resolution", "720p"))
                        preset = str(payload.get("preset", "Balanced"))
                        force = bool(payload.get("force", False))
                        last_rtt = payload.get("last_ms")
                        if isinstance(last_rtt, (int, float)) and last_rtt > 0:
                            engine.record_client_rtt(float(last_rtt))

                        t_start = time.perf_counter()
                        encoded = await loop.run_in_executor(capture_pool, engine.capture_encoded, res, preset, force, True)
                        total_host_ms = round((time.perf_counter() - t_start) * 1000.0, 2)
                        meta = {
                            "seq": seq,
                            "unchanged": encoded.unchanged,
                            "w": encoded.width,
                            "h": encoded.height,
                            "cap_ms": encoded.capture_ms,
                            "enc_ms": encoded.encode_ms,
                            "host_ms": total_host_ms,
                            "bytes": len(encoded.data),
                            "backend": encoded.backend,
                            "res": encoded.resolution,
                            "preset": encoded.preset,
                        }
                        if encoded.unchanged:
                            await ws.send_json({"op": "frame_unchanged", **meta})
                        else:
                            await ws.send_bytes(pack_binary_frame(meta, encoded.data))
                    finally:
                        frame_busy = False
                    continue

                if op == "rotate":
                    target = payload.get("target")
                    confirm = str(payload.get("confirm", ""))
                    if self._rotation_owner and self._rotation_owner != device_id:
                        await ws.send_json({"op": "rotation_error", "message": "Another session controls display rotation."})
                        continue
                    ok, msg, angle = await asyncio.to_thread(self.display_mgr.rotate_primary, target, confirm)
                    if ok:
                        self._rotation_owner = None if target == "restore" else device_id
                        # Re-create capture handles on the SAME capture worker thread so rotated bounds take effect!
                        await loop.run_in_executor(capture_pool, engine.reset_display)
                        displays = await asyncio.to_thread(list_displays, self.synthetic)
                        await ws.send_json({"op": "rotated", "angle": angle, "displays": displays, "message": msg})
                    else:
                        await ws.send_json({"op": "rotation_error", "message": msg})
                    continue

                if op in ("move", "down", "up", "click", "double", "right", "relative", "wheel", "key", "text", "combo"):
                    rect = displays[min(active_monitor - 1, len(displays) - 1)]
                    ok, reason = await asyncio.to_thread(self.input_ctl.handle, op, payload, rect)
                    if not ok:
                        await ws.send_json({"op": "error", "message": reason})
                    continue

                await ws.send_json({"op": "error", "message": f"Unknown operation: {op}"})
        finally:
            try:
                await loop.run_in_executor(capture_pool, engine.close)
            except Exception:
                pass
            capture_pool.shutdown(wait=False)
            if self._active_sockets.get(device_id) is ws:
                self._active_sockets.pop(device_id, None)
            if self._rotation_owner == device_id:
                self._rotation_owner = None
                # Auto-restore original PC orientation cleanly on disconnect.
                await asyncio.to_thread(self.display_mgr.rotate_primary, "restore", "primary")
            self._emit("connection", {"device_id": device_id, "name": device["name"], "online": False})

        return ws

    async def _require_auth_and_origin(self, request: web.Request) -> tuple[dict[str, Any] | None, web.Response | None]:
        if not self._check_origin(request):
            return None, web.json_response({"error": "Invalid origin."}, status=403)
        device = self._auth_device(request)
        if not device:
            return None, web.json_response({"error": "Authentication required."}, status=401)
        return device, None

    async def _handle_system(self, request: web.Request) -> web.Response:
        _, err = await self._require_auth_and_origin(request)
        if err:
            return err
        snap = await asyncio.to_thread(self.monitor.snapshot)
        snap["power"] = self.power.status()
        snap["online_devices"] = len(self._active_sockets)
        return web.json_response(snap)

    async def _handle_processes(self, request: web.Request) -> web.Response:
        _, err = await self._require_auth_and_origin(request)
        if err:
            return err
        procs = await asyncio.to_thread(self.monitor.top_processes, 25)
        return web.json_response({"processes": procs})

    async def _handle_power(self, request: web.Request) -> web.Response:
        _, err = await self._require_auth_and_origin(request)
        if err:
            return err
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"error": "Invalid JSON body."}, status=400)
        ok, message = self.power.schedule(
            str(body.get("action", "")),
            str(body.get("confirm", "")),
            int(body.get("delay_sec", 30)),
        )
        self._emit("power_changed", self.power.status())
        return web.json_response({"ok": ok, "message": message, "status": self.power.status()}, status=200 if ok else 400)

    async def _handle_rotate(self, request: web.Request) -> web.Response:
        device, err = await self._require_auth_and_origin(request)
        if err or device is None:
            return err or web.json_response({"error": "Unauthorized"}, status=401)
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"error": "Invalid JSON body."}, status=400)
        if self._rotation_owner and self._rotation_owner != device["device_id"]:
            return web.json_response({"error": "Another session controls display rotation."}, status=409)
        ok, msg, angle = await asyncio.to_thread(
            self.display_mgr.rotate_primary,
            body.get("target"),
            str(body.get("confirm", "")),
        )
        if ok:
            self._rotation_owner = device["device_id"] if body.get("target") != "restore" else None
        return web.json_response({"ok": ok, "message": msg, "angle": angle}, status=200 if ok else 400)

    async def _handle_file_zip(self, request: web.Request) -> web.StreamResponse:
        device = self._auth_device(request)
        if not device:
            return web.json_response({"error": "Authentication required."}, status=401)
        rel_path = request.query.get("path", "")
        try:
            label, entries = await asyncio.to_thread(self.files.iter_folder_files, rel_path)
            safe_name = "".join(ch if ch.isalnum() or ch in ("-", "_", ".") else "_" for ch in label) or "folder"
            tmp_zip = self.files.staging_dir / f"zip-{int(time.time() * 1000)}.zip"

            def _build_zip() -> Path:
                with zipfile.ZipFile(tmp_zip, "w", compression=zipfile.ZIP_STORED) as zf:
                    for full, arc in entries:
                        zf.write(full, arcname=arc)
                return tmp_zip

            await asyncio.to_thread(_build_zip)
            resp = web.StreamResponse(
                headers={
                    "Content-Type": "application/zip",
                    "Content-Disposition": f'attachment; filename="{safe_name}.zip"',
                    "Content-Length": str(tmp_zip.stat().st_size),
                }
            )
            await resp.prepare(request)
            try:
                with tmp_zip.open("rb") as fh:
                    while True:
                        chunk = fh.read(512 * 1024)
                        if not chunk:
                            break
                        await resp.write(chunk)
                await resp.write_eof()
            finally:
                tmp_zip.unlink(missing_ok=True)
            return resp
        except FileSecurityError as exc:
            return web.json_response({"error": str(exc)}, status=403)
        except FileNotFoundError as exc:
            return web.json_response({"error": str(exc)}, status=404)
        except Exception as exc:
            return web.json_response({"error": str(exc)}, status=400)

    async def _handle_file_preview(self, request: web.Request) -> web.StreamResponse:
        device = self._auth_device(request)
        if not device:
            return web.json_response({"error": "Authentication required."}, status=401)
        rel_path = request.query.get("path", "")
        try:
            target = self.files.resolve_safe(rel_path, allow_root=False)
            if not target.exists() or not target.is_file():
                return web.json_response({"error": "File not found."}, status=404)
            info = self.files.file_info(rel_path)
            return web.FileResponse(path=target, headers={"Content-Type": info["mime"]})
        except FileSecurityError as exc:
            return web.json_response({"error": str(exc)}, status=403)
        except Exception as exc:
            return web.json_response({"error": str(exc)}, status=400)

    async def _handle_file(self, request: web.Request) -> web.Response:
        _, err = await self._require_auth_and_origin(request)
        if err:
            return err
        q = request.query
        op = q.get("op", "list")
        rel_path = q.get("path", "")
        try:
            if op == "list":
                sort = q.get("sort", "name")
                desc = q.get("desc", "0") == "1"
                search = q.get("search", "")
                res = await asyncio.to_thread(self.files.list_dir, rel_path, search, sort, desc)
                return web.json_response(res)
            if op == "mkdir":
                return web.json_response(await asyncio.to_thread(self.files.mkdir, rel_path))
            if op == "rename":
                return web.json_response(await asyncio.to_thread(self.files.rename, rel_path, q.get("new", "")))
            if op == "delete":
                return web.json_response(await asyncio.to_thread(self.files.delete, rel_path, q.get("confirm", "")))
            if op == "info":
                return web.json_response(await asyncio.to_thread(self.files.file_info, rel_path))
            if op == "digest":
                return web.json_response(await asyncio.to_thread(self.files.file_digest, rel_path))
            if op == "read":
                offset = int(q.get("offset", "0"))
                length = int(q.get("length", str(1024 * 1024)))
                data, chunk_hash, total_size, mod_id = await asyncio.to_thread(
                    self.files.read_chunk, rel_path, offset, length
                )
                return web.Response(
                    body=data,
                    content_type="application/octet-stream",
                    headers={
                        "X-Chunk-SHA256": chunk_hash,
                        "X-Total-Size": str(total_size),
                        "X-Mod-Id": mod_id,
                        "X-Offset": str(offset),
                    },
                )
            if op == "init":
                upload_id = q.get("upload_id", "")
                total_size = int(q.get("size", "0"))
                return web.json_response(await asyncio.to_thread(self.files.upload_init, upload_id, rel_path, total_size))
            if op == "status":
                return web.json_response(await asyncio.to_thread(self.files.upload_status, q.get("upload_id", "")))
            if op == "put":
                upload_id = q.get("upload_id", "")
                offset = int(q.get("offset", "0"))
                expected = request.headers.get("X-Chunk-SHA256", "")
                raw = await request.read()
                res = await asyncio.to_thread(self.files.upload_chunk, upload_id, offset, raw, expected)
                return web.json_response(res)
            if op == "finish":
                upload_id = q.get("upload_id", "")
                expected_total = request.headers.get("X-File-SHA256", "")
                res = await asyncio.to_thread(self.files.upload_finish, upload_id, expected_total)
                self._emit("files_changed", res)
                return web.json_response(res)
            if op == "cancel":
                return web.json_response(await asyncio.to_thread(self.files.upload_cancel, q.get("upload_id", "")))
            return web.json_response({"error": f"Unsupported file op: {op}"}, status=400)
        except FileSecurityError as exc:
            return web.json_response({"error": str(exc)}, status=403)
        except FileConflictError as exc:
            return web.json_response({"error": str(exc)}, status=409)
        except FileNotFoundError as exc:
            return web.json_response({"error": str(exc)}, status=404)
        except Exception as exc:
            return web.json_response({"error": str(exc)}, status=400)

    async def start(self) -> None:
        if self._running:
            return
        app = self.build_app()
        ssl_ctx = build_ssl_context(self.tls_info["cert_path"], self.tls_info["key_path"])
        runner = web.AppRunner(app, access_log=None)
        try:
            await runner.setup()
            site = web.TCPSite(runner, host=self.bind_ip, port=self.port, ssl_context=ssl_ctx)
            await site.start()
        except Exception:
            await runner.cleanup()
            raise
        self._runner = runner
        self._site = site
        # Capture ephemeral port when port=0 is used in automated tests.
        server_sockets = self._site._server.sockets if self._site._server else []
        if server_sockets:
            self.actual_port = server_sockets[0].getsockname()[1]
        self.expected_origin = f"https://{self.bind_ip}:{self.actual_port}"
        self._running = True
        self._emit("server_state", {"running": True, "origin": self.origin})

    async def stop(self) -> None:
        if not self._running:
            return
        self.power.cancel()
        for ws in list(self._active_sockets.values()):
            if not ws.closed:
                await ws.close(code=1001, message=b"Server stopping")
        self._active_sockets.clear()
        if self._runner is not None:
            await self._runner.cleanup()
        self._runner = None
        self._site = None
        self._running = False
        self._emit("server_state", {"running": False, "origin": self.origin})
