"""
Comprehensive automated tests for MyPC Remote (AGY standalone build).
Uses synthetic frames, dry-run input/display/power guards, and disposable temp dirs.
Zero real mouse/keyboard input, zero personal desktop capture, zero real power actions.

Developed by PRxVoidBorn.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import struct
import sys
import tempfile
import time
import unittest
from pathlib import Path

from aiohttp import ClientSession, TCPConnector, WSMsgType

from host.capture import CaptureEngine, compute_target_size
from host.config import SettingsStore, is_private_lan_ip, is_same_subnet_or_loopback, resolve_theme
from host.display import DisplayManager
from host.files import FileConflictError, FileSecurityError, SharedFileManager
from host.input_ctl import InputController, norm_to_screen
from host.monitor import PowerScheduler, SystemMonitor
from host.security import (
    PAIR_MAX_ATTEMPTS,
    PairingManager,
    build_pairing_payload,
    dpapi_protect,
    dpapi_unprotect,
    ensure_tls_certificate,
    is_origin_allowed,
    render_qr_image,
)
from host.server import RemoteHostServer, pack_binary_frame


class TestConfigAndTheme(unittest.TestCase):
    def test_default_theme_is_amoled_green(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = SettingsStore(Path(tmp))
            self.assertEqual(store.get("appearance_mode"), "AMOLED")
            self.assertEqual(store.get("accent_color"), "Green")
            self.assertFalse(store.get("vpn_enabled"))
            store.set("vpn_enabled", True)
            self.assertFalse(store.get("vpn_enabled"))  # VPN intentionally kept disabled

    def test_legacy_matrix_falls_back_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "settings.json"
            cfg.write_text(json.dumps({"appearance_mode": "Matrix", "accent_color": "Neon"}), encoding="utf-8")
            store = SettingsStore(Path(tmp))
            self.assertEqual(store.get("appearance_mode"), "Dark")
            self.assertEqual(store.get("accent_color"), "Green")

    def test_amoled_uses_pitch_black(self) -> None:
        t = resolve_theme("AMOLED", "Green")
        self.assertEqual(t["bg"], "#000000")
        self.assertEqual(t["titlebar_bg"], "#000000")
        self.assertTrue(t["immersive_dark"])

    def test_private_ip_and_subnet_checks(self) -> None:
        self.assertTrue(is_private_lan_ip("192.168.1.10"))
        self.assertFalse(is_private_lan_ip("8.8.8.8"))
        self.assertFalse(is_private_lan_ip("127.0.0.1"))
        self.assertTrue(is_same_subnet_or_loopback("192.168.1.42", "192.168.1.10", "255.255.255.0"))
        self.assertFalse(is_same_subnet_or_loopback("192.168.20.42", "192.168.1.10", "255.255.255.0"))
        self.assertTrue(is_same_subnet_or_loopback("127.0.0.1", "127.0.0.1"))


class TestSecurity(unittest.TestCase):
    @unittest.skipUnless(sys.platform == "win32", "Windows DPAPI test")
    def test_dpapi_roundtrip(self) -> None:
        secret = b"prxvoidborn-test-secret-bytes"
        enc = dpapi_protect(secret)
        self.assertNotEqual(enc, secret)
        self.assertEqual(dpapi_unprotect(enc), secret)

    def test_tls_cert_and_qr(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            info = ensure_tls_certificate(Path(tmp), bind_ip="127.0.0.1")
            self.assertTrue(info["cert_path"].exists())
            self.assertTrue(info["key_path"].exists())
            self.assertEqual(len(info["fingerprint_sha256"]), 64)
            uri = build_pairing_payload("https://192.168.1.10:8444", "ABC234", info["fingerprint_sha256"], time.time() + 120)
            self.assertIn("mypcremote://pair?", uri)
            img = render_qr_image(uri, size=180)
            self.assertEqual(img.size, (180, 180))

    def test_pairing_single_use_and_lockout(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pm = PairingManager(Path(tmp), use_dpapi=False)
            self.assertFalse(pm.get_active_code_info()["had_code"])
            code, _ = pm.generate_code(ttl=60)
            self.assertTrue(pm.get_active_code_info()["had_code"])
            ok, token, meta = pm.redeem_code(code, "Pixel Test")
            self.assertTrue(ok)
            self.assertIsNotNone(meta)
            self.assertIsNotNone(pm.verify_token(token))
            # Single-use: second redeem must fail
            ok2, _, _ = pm.redeem_code(code, "Replay")
            self.assertFalse(ok2)
            # Revoke invalidates token
            self.assertTrue(pm.revoke_device(meta["device_id"]))
            self.assertIsNone(pm.verify_token(token))
            # Brute-force lockout
            pm.generate_code(ttl=60)
            for _ in range(PAIR_MAX_ATTEMPTS):
                ok_bad, _, _ = pm.redeem_code("ZZZZZZ")
                self.assertFalse(ok_bad)
            self.assertTrue(pm.get_active_code_info()["locked_out"])

    def test_origin_enforcement(self) -> None:
        self.assertTrue(is_origin_allowed("https://192.168.1.10:8444", "https://192.168.1.10:8444"))
        self.assertFalse(is_origin_allowed("https://evil.example", "https://192.168.1.10:8444"))
        self.assertFalse(is_origin_allowed(None, "https://192.168.1.10:8444"))


class TestFiles(unittest.TestCase):
    def test_traversal_and_reserved_names_blocked(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fm = SharedFileManager(Path(tmp))
            for bad in ("../secret.txt", "a/../../b", "C:\\Windows\\System32", "CON", "NUL.txt", ".mypc_staging/x"):
                with self.assertRaises(FileSecurityError, msg=bad):
                    fm.resolve_safe(bad, allow_root=False)

    def test_chunked_resumable_upload_and_no_overwrite(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fm = SharedFileManager(Path(tmp))
            payload = b"AGY-CHUNK-DATA-" * 10000
            uid = "abcdef0123456789abcdef0123456789"
            init = fm.upload_init(uid, "sample.bin", len(payload))
            self.assertEqual(init["offset"], 0)
            part1 = payload[:4096]
            part2 = payload[4096:]
            h1 = hashlib.sha256(part1).hexdigest()
            h2 = hashlib.sha256(part2).hexdigest()
            # Corrupted hash rejected
            with self.assertRaises(FileSecurityError):
                fm.upload_chunk(uid, 0, part1, "0" * 64)
            # Good chunk 1
            r1 = fm.upload_chunk(uid, 0, part1, h1)
            self.assertEqual(r1["offset"], len(part1))
            # Resume check
            status = fm.upload_status(uid)
            self.assertEqual(status["offset"], len(part1))
            # Good chunk 2
            fm.upload_chunk(uid, len(part1), part2, h2)
            fin = fm.upload_finish(uid, hashlib.sha256(payload).hexdigest())
            self.assertEqual(fin["size"], len(payload))
            # Overwrite blocked
            with self.assertRaises(FileConflictError):
                fm.upload_init("11112222333344445555666677778888", "sample.bin", 10)
            # Delete requires exact name
            with self.assertRaises(FileSecurityError):
                fm.delete("sample.bin", "wrong.bin")
            fm.delete("sample.bin", "sample.bin")

    def test_folder_zip_listing_is_sandboxed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fm = SharedFileManager(Path(tmp))
            (Path(tmp) / "docs").mkdir()
            (Path(tmp) / "docs" / "note.txt").write_text("hi", encoding="utf-8")
            label, items = fm.iter_folder_files("docs")
            self.assertEqual(label, "docs")
            self.assertEqual(len(items), 1)
            self.assertEqual(items[0][1], "note.txt")
            with self.assertRaises(FileSecurityError):
                fm.iter_folder_files("../outside")


class TestCaptureAndControls(unittest.TestCase):
    def test_synthetic_capture_idle_suppression_and_scaling(self) -> None:
        self.assertEqual(compute_target_size(1920, 1080, "720p"), (1280, 720))
        eng = CaptureEngine(synthetic=True, synthetic_size=(1280, 720))
        eng.set_synthetic_static(True)
        f1 = eng.capture_encoded("720p", "Balanced")
        self.assertFalse(f1.unchanged)
        self.assertGreater(len(f1.data), 500)
        f2 = eng.capture_encoded("720p", "Balanced")
        self.assertTrue(f2.unchanged)
        eng.set_synthetic_static(False)
        f3 = eng.capture_encoded("720p", "Balanced")
        self.assertFalse(f3.unchanged)
        eng.close()

    def test_binary_frame_pack_roundtrip(self) -> None:
        packed = pack_binary_frame({"seq": 7, "backend": "synthetic"}, b"\xff\xd8JPEG")
        hlen = struct.unpack(">I", packed[:4])[0]
        meta = json.loads(packed[4 : 4 + hlen].decode("utf-8"))
        self.assertEqual(meta["seq"], 7)
        self.assertEqual(packed[4 + hlen :], b"\xff\xd8JPEG")

    def test_input_and_display_and_power_dry_run(self) -> None:
        self.assertEqual(norm_to_screen(0.5, 0.5, {"left": 0, "top": 0, "width": 1001, "height": 501}), (500, 250))
        ctl = InputController(dry_run=True)
        ok, _ = ctl.handle("click", {"x": 0.25, "y": 0.75}, {"left": 0, "top": 0, "width": 1280, "height": 720})
        self.assertTrue(ok)
        self.assertEqual(ctl.recorded[-1]["op"], "click")
        ok_c, _ = ctl.handle("combo", {"value": "copy"}, {"left": 0, "top": 0, "width": 1280, "height": 720})
        self.assertTrue(ok_c)
        self.assertEqual(ctl.recorded[-1]["value"], "copy")

        dm = DisplayManager(dry_run=True)
        ok_no, _, _ = dm.rotate_primary(1, "wrong")
        self.assertFalse(ok_no)
        ok_yes, _, angle = dm.rotate_primary(1, "primary")
        self.assertTrue(ok_yes)
        self.assertEqual(angle, 1)

        ps = PowerScheduler(dry_run=True)
        ok_p, _ = ps.schedule("shutdown", "shutdown", 60)
        self.assertTrue(ok_p)
        self.assertTrue(ps.status()["scheduled"])
        self.assertTrue(ps.cancel())
        self.assertFalse(ps.status()["scheduled"])

    def test_monitor_returns_honest_values(self) -> None:
        mon = SystemMonitor(cache_seconds=0.0)
        snap = mon.snapshot()
        self.assertIn("cpu_percent", snap)
        self.assertIn("cpu_temp_status", snap)
        self.assertIn("ram_percent", snap)


class TestEndToEndServer(unittest.IsolatedAsyncioTestCase):
    async def test_https_pairing_ws_binary_frame_and_file_api(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data"
            shared_dir = Path(tmp) / "shared"
            server = RemoteHostServer(
                data_dir=data_dir,
                shared_folder=shared_dir,
                bind_ip="127.0.0.1",
                port=0,
                synthetic=True,
                dry_run=True,
            )
            await server.start()
            try:
                origin = server.origin
                conn = TCPConnector(ssl=False)  # Loopback self-signed test cert
                async with ClientSession(connector=conn) as session:
                    # Reject wrong origin
                    bad = await session.post(f"{origin}/v2/pair", json={"code": "XXXXXX"}, headers={"Origin": "https://evil.test"})
                    self.assertEqual(bad.status, 403)

                    # Pair with real one-time code
                    code, _ = server.pairing.generate_code()
                    pair = await session.post(f"{origin}/v2/pair", json={"code": code, "device_name": "TestPhone"}, headers={"Origin": origin})
                    self.assertEqual(pair.status, 200)
                    pdata = await pair.json()
                    auth_headers = {"Origin": origin, "Authorization": f"Bearer {pdata['token']}"}

                    # WebSocket hello + binary frame
                    async with session.ws_connect(f"{origin.replace('https://', 'wss://')}/v2/session", headers=auth_headers) as ws:
                        hello = await ws.receive_json()
                        self.assertEqual(hello["op"], "hello")
                        self.assertTrue(hello["binary_frames"])
                        await ws.send_json({"op": "frame", "resolution": "720p", "preset": "Balanced", "force": True})
                        msg = await ws.receive()
                        self.assertEqual(msg.type, WSMsgType.BINARY)
                        hlen = struct.unpack(">I", msg.data[:4])[0]
                        meta = json.loads(msg.data[4 : 4 + hlen].decode("utf-8"))
                        self.assertEqual(meta["backend"], "synthetic")
                        self.assertGreater(meta["bytes"], 500)

                        # Dry-run input succeeds safely
                        await ws.send_json({"op": "click", "x": 0.5, "y": 0.5})
                        await ws.send_json({"op": "ping", "value": 42})
                        pong = await ws.receive_json()
                        self.assertEqual(pong["op"], "pong")
                        self.assertEqual(pong["value"], 42)

                    # Authenticated file upload via HTTP
                    uid = "aaaa1111bbbb2222cccc3333dddd4444"
                    body = b"Hello from MyPC Remote AGY test!"
                    sha = hashlib.sha256(body).hexdigest()
                    r_init = await session.post(f"{origin}/v2/file?op=init&upload_id={uid}&path=hello.txt&size={len(body)}", headers=auth_headers)
                    self.assertEqual(r_init.status, 200)
                    r_put = await session.post(
                        f"{origin}/v2/file?op=put&upload_id={uid}&offset=0",
                        headers={**auth_headers, "X-Chunk-SHA256": sha},
                        data=body,
                    )
                    self.assertEqual(r_put.status, 200)
                    r_fin = await session.post(f"{origin}/v2/file?op=finish&upload_id={uid}", headers={**auth_headers, "X-File-SHA256": sha})
                    self.assertEqual(r_fin.status, 200)
                    self.assertEqual((shared_dir / "hello.txt").read_bytes(), body)
            finally:
                await server.stop()


if __name__ == "__main__":
    unittest.main()
