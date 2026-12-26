"""
Security primitives for MyPC Remote:
- Windows DPAPI secret storage (ctypes, zero external deps)
- Local ECDSA P-256 TLS certificate + SHA-256 fingerprint
- Single-use, 2-minute expiring pairing codes with brute-force lockout
- Paired device token registry (SHA-256 hashes only) + revocation
- Strict Origin header validation & local QR code generation

Developed by PRxVoidBorn.
"""

from __future__ import annotations

import base64
import ctypes
import ctypes.wintypes as wintypes
import datetime
import hashlib
import hmac
import io
import json
import os
import secrets
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any
from urllib.parse import quote

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from PIL import Image
import qrcode

PAIR_CODE_TTL_SECONDS = 120
PAIR_MAX_ATTEMPTS = 5
PAIR_LOCKOUT_SECONDS = 60
DEVICE_TOKEN_TTL_SECONDS = 90 * 24 * 3600  # 90 days
SESSION_COOKIE_NAME = "mypc_agy_device"


# ---------------------------------------------------------------------------
# Windows DPAPI Protection
# ---------------------------------------------------------------------------

class _DATA_BLOB(ctypes.Structure):
    _fields_ = [
        ("cbData", wintypes.DWORD),
        ("pbData", ctypes.POINTER(ctypes.c_char)),
    ]


def _dpapi_available() -> bool:
    return sys.platform == "win32"


def dpapi_protect(plaintext: bytes, entropy: bytes = b"MyPC-Remote-AGY-v1") -> bytes:
    """Encrypt bytes using Windows DPAPI (current user scope)."""
    if not _dpapi_available():
        raise RuntimeError("Windows DPAPI is only available on Windows.")
    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32
    in_buf = ctypes.create_string_buffer(plaintext, len(plaintext))
    ent_buf = ctypes.create_string_buffer(entropy, len(entropy))
    in_blob = _DATA_BLOB(len(plaintext), in_buf)
    ent_blob = _DATA_BLOB(len(entropy), ent_buf)
    out_blob = _DATA_BLOB()
    ok = crypt32.CryptProtectData(
        ctypes.byref(in_blob),
        "MyPC Remote secret",
        ctypes.byref(ent_blob),
        None,
        None,
        0x01,  # CRYPTPROTECT_UI_FORBIDDEN
        ctypes.byref(out_blob),
    )
    if not ok:
        raise ctypes.WinError()
    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        kernel32.LocalFree(out_blob.pbData)


def dpapi_unprotect(ciphertext: bytes, entropy: bytes = b"MyPC-Remote-AGY-v1") -> bytes:
    """Decrypt bytes previously encrypted with dpapi_protect."""
    if not _dpapi_available():
        raise RuntimeError("Windows DPAPI is only available on Windows.")
    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32
    in_buf = ctypes.create_string_buffer(ciphertext, len(ciphertext))
    ent_buf = ctypes.create_string_buffer(entropy, len(entropy))
    in_blob = _DATA_BLOB(len(ciphertext), in_buf)
    ent_blob = _DATA_BLOB(len(entropy), ent_buf)
    out_blob = _DATA_BLOB()
    ok = crypt32.CryptUnprotectData(
        ctypes.byref(in_blob),
        None,
        ctypes.byref(ent_blob),
        None,
        None,
        0x01,  # CRYPTPROTECT_UI_FORBIDDEN
        ctypes.byref(out_blob),
    )
    if not ok:
        raise ctypes.WinError()
    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        kernel32.LocalFree(out_blob.pbData)


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".sec-", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        os.replace(tmp_name, path)
    finally:
        if os.path.exists(tmp_name):
            try:
                os.remove(tmp_name)
            except OSError:
                pass


# ---------------------------------------------------------------------------
# TLS Certificate Management
# ---------------------------------------------------------------------------

def ensure_tls_certificate(data_dir: Path, bind_ip: str = "127.0.0.1") -> dict[str, Any]:
    """
    Ensure a local ECDSA P-256 self-signed TLS certificate exists.
    Private key is stored DPAPI-encrypted on Windows; a temporary PEM is only
    materialized when building an SSLContext and deleted immediately after.
    """
    import ipaddress

    tls_dir = Path(data_dir) / "tls"
    tls_dir.mkdir(parents=True, exist_ok=True)
    cert_path = tls_dir / "server.crt.pem"
    key_path = tls_dir / "server.key.dpapi"
    meta_path = tls_dir / "meta.json"

    regenerate = not (cert_path.exists() and key_path.exists() and meta_path.exists())
    if not regenerate:
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            if bind_ip not in meta.get("ips", []):
                regenerate = True
            cert = x509.load_pem_x509_certificate(cert_path.read_bytes())
            if cert.not_valid_after_utc <= datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(days=7):
                regenerate = True
        except Exception:
            regenerate = True

    if regenerate:
        priv = ec.generate_private_key(ec.SECP256R1())
        subject = issuer = x509.Name(
            [
                x509.NameAttribute(NameOID.COMMON_NAME, "MyPC Remote Local Host"),
                x509.NameAttribute(NameOID.ORGANIZATION_NAME, "PRxVoidBorn"),
            ]
        )
        san_entries: list[x509.GeneralName] = [
            x509.DNSName("localhost"),
            x509.IPAddress(ipaddress.ip_address("127.0.0.1")),
        ]
        ips_recorded = ["127.0.0.1"]
        if bind_ip != "127.0.0.1":
            try:
                san_entries.append(x509.IPAddress(ipaddress.ip_address(bind_ip)))
                ips_recorded.append(bind_ip)
            except ValueError:
                pass
        now = datetime.datetime.now(datetime.timezone.utc)
        cert = (
            x509.CertificateBuilder()
            .subject_name(subject)
            .issuer_name(issuer)
            .public_key(priv.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(minutes=5))
            .not_valid_after(now + datetime.timedelta(days=365))
            .add_extension(x509.SubjectAlternativeName(san_entries), critical=False)
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .sign(priv, hashes.SHA256())
        )
        cert_pem = cert.public_bytes(serialization.Encoding.PEM)
        key_pem = priv.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
        _atomic_write_bytes(cert_path, cert_pem)
        protected_key = dpapi_protect(key_pem) if _dpapi_available() else key_pem
        _atomic_write_bytes(key_path, protected_key)
        fp_hex = cert.fingerprint(hashes.SHA256()).hex()
        _atomic_write_bytes(
            meta_path,
            json.dumps({"fingerprint_sha256": fp_hex, "ips": ips_recorded}, indent=2).encode("utf-8"),
        )
    else:
        cert = x509.load_pem_x509_certificate(cert_path.read_bytes())
        fp_hex = cert.fingerprint(hashes.SHA256()).hex()

    return {
        "cert_path": cert_path,
        "key_path": key_path,
        "fingerprint_sha256": fp_hex,
        "fingerprint_display": format_fingerprint(fp_hex),
    }


def format_fingerprint(fp_hex: str) -> str:
    clean = fp_hex.upper().replace(":", "")
    return ":".join(clean[i : i + 4] for i in range(0, min(len(clean), 32), 4))


def build_ssl_context(cert_path: Path, key_path: Path):
    """Build a hardened TLS 1.2+ server SSLContext without leaving plaintext keys on disk."""
    import ssl

    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.set_ciphers("ECDHE+AESGCM:ECDHE+CHACHA20")
    key_bytes = key_path.read_bytes()
    if _dpapi_available():
        key_bytes = dpapi_unprotect(key_bytes)

    fd, tmp_key = tempfile.mkstemp(prefix=".tls-", suffix=".key", dir=str(cert_path.parent))
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(key_bytes)
        ctx.load_cert_chain(certfile=str(cert_path), keyfile=tmp_key)
    finally:
        # Overwrite and remove temp plaintext key right after OpenSSL loads it.
        try:
            with open(tmp_key, "wb") as fh:
                fh.write(b"\x00" * len(key_bytes))
            os.remove(tmp_key)
        except OSError:
            pass
    return ctx


# ---------------------------------------------------------------------------
# Pairing & Device Registry
# ---------------------------------------------------------------------------

def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _random_pair_code() -> str:
    # Unambiguous uppercase alphanumeric characters (no 0/O/1/I confusion).
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    return "".join(secrets.choice(alphabet) for _ in range(6))


class PairingManager:
    """Manages expiring one-time pairing codes and DPAPI-protected paired devices."""

    def __init__(self, data_dir: Path, use_dpapi: bool | None = None) -> None:
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.registry_path = self.data_dir / "devices.dat"
        self.use_dpapi = _dpapi_available() if use_dpapi is None else (use_dpapi and _dpapi_available())
        self._lock = threading.Lock()
        self._code: str | None = None
        self._code_expires_at: float = 0.0
        self._had_code: bool = False
        self._failed_attempts: int = 0
        self._lockout_until: float = 0.0
        self._devices: dict[str, dict[str, Any]] = self._load_devices()

    def _load_devices(self) -> dict[str, dict[str, Any]]:
        if not self.registry_path.exists():
            return {}
        try:
            raw = self.registry_path.read_bytes()
            decoded = dpapi_unprotect(raw) if self.use_dpapi else raw
            payload = json.loads(decoded.decode("utf-8"))
            if isinstance(payload, dict) and payload.get("version") == 1:
                devices = payload.get("devices", {})
                if isinstance(devices, dict):
                    now = time.time()
                    return {
                        k: v
                        for k, v in devices.items()
                        if isinstance(v, dict) and float(v.get("expires_at", 0)) > now
                    }
        except Exception:
            pass
        return {}

    def _save_devices(self) -> None:
        payload = json.dumps({"version": 1, "devices": self._devices}, indent=2).encode("utf-8")
        encoded = dpapi_protect(payload) if self.use_dpapi else payload
        _atomic_write_bytes(self.registry_path, encoded)

    def generate_code(self, ttl: int = PAIR_CODE_TTL_SECONDS) -> tuple[str, float]:
        with self._lock:
            self._code = _random_pair_code()
            self._code_expires_at = time.time() + ttl
            self._had_code = True
            self._failed_attempts = 0
            return self._code, self._code_expires_at

    def get_active_code_info(self) -> dict[str, Any]:
        with self._lock:
            now = time.time()
            remaining = max(0, int(self._code_expires_at - now)) if self._code else 0
            active = bool(self._code and remaining > 0)
            return {
                "code": self._code if active else "",
                "expires_in": remaining,
                "active": active,
                "had_code": self._had_code,
                "locked_out": now < self._lockout_until,
                "lockout_remaining": max(0, int(self._lockout_until - now)),
            }

    def redeem_code(self, submitted_code: str, device_name: str = "Mobile device") -> tuple[bool, str, dict[str, Any] | None]:
        """
        Validate a one-time pairing code.
        Returns (ok, error_or_token, device_meta).
        """
        now = time.time()
        with self._lock:
            if now < self._lockout_until:
                return False, "Too many failed attempts. Wait before retrying.", None
            if not self._code or now >= self._code_expires_at:
                self._code = None
                return False, "Pairing code expired. Generate a new code on the PC.", None
            normalized = submitted_code.strip().upper().replace("-", "").replace(" ", "")
            if not hmac.compare_digest(normalized, self._code):
                self._failed_attempts += 1
                if self._failed_attempts >= PAIR_MAX_ATTEMPTS:
                    self._lockout_until = now + PAIR_LOCKOUT_SECONDS
                    self._code = None
                    return False, "Too many invalid codes. Pairing locked for 60 seconds.", None
                return False, "Invalid pairing code.", None

            # Single-use: consume immediately.
            self._code = None
            self._code_expires_at = 0.0
            self._failed_attempts = 0

            token = secrets.token_urlsafe(32)
            token_hash = _hash_token(token)
            device_id = secrets.token_hex(6)
            safe_name = (device_name or "Mobile device").strip()[:48] or "Mobile device"
            meta = {
                "device_id": device_id,
                "name": safe_name,
                "paired_at": now,
                "last_seen": now,
                "expires_at": now + DEVICE_TOKEN_TTL_SECONDS,
            }
            self._devices[token_hash] = meta
            self._save_devices()
            return True, token, dict(meta)

    def verify_token(self, token: str | None) -> dict[str, Any] | None:
        if not token:
            return None
        token_hash = _hash_token(token)
        with self._lock:
            meta = self._devices.get(token_hash)
            if not meta:
                return None
            now = time.time()
            if now >= float(meta.get("expires_at", 0)):
                del self._devices[token_hash]
                self._save_devices()
                return None
            meta["last_seen"] = now
            return dict(meta)

    def revoke_device(self, device_id: str) -> bool:
        with self._lock:
            target_hash = None
            for th, meta in self._devices.items():
                if meta.get("device_id") == device_id:
                    target_hash = th
                    break
            if not target_hash:
                return False
            del self._devices[target_hash]
            self._save_devices()
            return True

    def list_devices(self) -> list[dict[str, Any]]:
        with self._lock:
            now = time.time()
            return [
                dict(meta)
                for meta in self._devices.values()
                if float(meta.get("expires_at", 0)) > now
            ]


def build_pairing_payload(origin: str, code: str, fingerprint_sha256: str, expires_at: float) -> str:
    """Build a compact pairing URI carrying origin, one-time code, TLS pin, and expiry."""
    params = (
        f"origin={quote(origin, safe='')}"
        f"&code={quote(code, safe='')}"
        f"&pin={quote(fingerprint_sha256, safe='')}"
        f"&exp={int(expires_at)}"
        f"&v=2"
    )
    return f"mypcremote://pair?{params}"


def render_qr_image(payload: str, size: int = 220, fg: str = "#000000", bg: str = "#ffffff") -> Image.Image:
    """Render a high-contrast QR code Pillow image locally without any network call."""
    qr = qrcode.QRCode(
        version=None,
        error_correction=qrcode.constants.ERROR_CORRECT_M,
        box_size=8,
        border=2,
    )
    qr.add_data(payload)
    qr.make(fit=True)
    img = qr.make_image(fill_color=fg, back_color=bg).convert("RGB")
    return img.resize((size, size), Image.Resampling.NEAREST)


def is_origin_allowed(origin_header: str | None, expected_origin: str) -> bool:
    """Require an exact case-insensitive Origin match for state-changing requests."""
    if not origin_header:
        return False
    return origin_header.strip().rstrip("/").lower() == expected_origin.strip().rstrip("/").lower()


def extract_bearer_or_cookie(headers: Any, cookies: Any) -> str | None:
    auth = headers.get("Authorization", "") if headers else ""
    if auth.lower().startswith("bearer "):
        token = auth[7:].strip()
        if token:
            return token
    if cookies and SESSION_COOKIE_NAME in cookies:
        return cookies.get(SESSION_COOKIE_NAME)
    return None
