# Security Model — VoidLink

Owner / Developer: **PRxVoidBorn**

## Protections Included
- **LAN-only binding:** Binds strictly to the user-selected private RFC1918 IPv4 adapter and checks connecting clients belong to that subnet (or loopback during tests).
- **TLS 1.2+ encryption:** Locally generated ECDSA P-256 certificate (`ECDHE+AESGCM:ECDHE+CHACHA20`) with SHA-256 fingerprint displayed on PC and embedded in the pairing URI.
- **Certificate pinning:** The Android client verifies the exact SHA-256 DER digest of the server certificate on both pairing requests and WebView connections.
- **Windows DPAPI storage:** TLS private key and paired-device registry are encrypted with `CryptProtectData` (current-user scope). Only SHA-256 token digests are stored.
- **Single-use pairing codes:** 6-character unambiguous codes expire in 120 seconds, are consumed immediately on use, and lock out for 60 seconds after 5 failed attempts.
- **Strict Origin & headers:** Exact `Origin` verification on POST and WebSocket upgrade routes, `HttpOnly; Secure; SameSite=Strict` cookies, strict CSP, `nosniff`, and `X-Frame-Options: DENY`.
- **Sandboxed file access:** Canonical path resolution blocks `..`, drive letters, absolute paths, symlinks, Windows reserved device names (`CON`, `NUL`, `COM1`…), and internal staging files. No silent overwrites; delete requires exact filename confirmation.
- **No hidden control or shell:** No arbitrary remote shell endpoint, no silent background hosting by default, no cloud relay, no telemetry, and off-site VPN remains disabled.

## Out of Scope / Warnings
- Do **not** forward port `8444` on your router or expose this host to the public internet.
- Paired devices have interactive desktop control; revoke untrusted devices immediately in **Devices**.
- On Android, `FLAG_SECURE` is intentionally omitted so screenshots and `scrcpy` mirroring work — be mindful when mirroring sensitive content.
