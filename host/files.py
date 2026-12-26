"""
Sandboxed shared-folder file manager & chunked SHA-256 resumable transfers.
Strictly enforces:
- Canonical containment inside the single authorized root folder
- Blocks directory traversal (..), symlink escapes, drive letters, reserved names
- Never silently overwrites or deletes files
- Streams 1 MiB chunks (never loads entire large files into RAM)
- Preserves partial uploads for resume/recovery across interruptions

Developed by PRxVoidBorn.
"""

from __future__ import annotations

import hashlib
import json
import mimetypes
import os
import re
import threading
import time
from pathlib import Path
from typing import Any

CHUNK_SIZE = 1024 * 1024  # 1 MiB
MAX_CHUNK_BYTES = 1024 * 1024 + 64
RESERVED_WIN_NAMES = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}
UPLOAD_ID_RE = re.compile(r"^[a-fA-F0-9]{16,64}$")


class FileSecurityError(ValueError):
    pass


class FileConflictError(RuntimeError):
    pass


def _validate_segment(seg: str) -> str:
    if not seg or seg in (".", ".."):
        raise FileSecurityError("Invalid path segment.")
    if any(ch in seg for ch in ('/', '\\', ':', '\x00', '*', '?', '"', '<', '>', '|')):
        raise FileSecurityError("Path contains unsafe characters.")
    if seg.endswith(" ") or seg.endswith("."):
        raise FileSecurityError("Trailing spaces or dots are not allowed.")
    stem = seg.split(".")[0].upper()
    if stem in RESERVED_WIN_NAMES:
        raise FileSecurityError(f"Reserved Windows name blocked: {seg}")
    return seg


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            block = fh.read(CHUNK_SIZE)
            if not block:
                break
            h.update(block)
    return h.hexdigest()


class SharedFileManager:
    """Thread-safe file manager scoped strictly to a single authorized directory."""

    def __init__(self, root_dir: Path, staging_dir: Path | None = None) -> None:
        self.root = Path(root_dir).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        root_tag = hashlib.sha256(str(self.root).lower().encode("utf-8")).hexdigest()[:12]
        self.staging_dir = (Path(staging_dir) if staging_dir else self.root / ".mypc_staging" / root_tag).resolve()
        self.staging_dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()

    def set_root(self, new_root: Path) -> None:
        with self._lock:
            resolved = Path(new_root).resolve()
            if not resolved.exists() or not resolved.is_dir():
                raise FileNotFoundError("Selected folder does not exist.")
            self.root = resolved
            root_tag = hashlib.sha256(str(self.root).lower().encode("utf-8")).hexdigest()[:12]
            self.staging_dir = (self.root / ".mypc_staging" / root_tag).resolve()
            self.staging_dir.mkdir(parents=True, exist_ok=True)

    def resolve_safe(self, rel_path: str, allow_root: bool = True) -> Path:
        raw = (rel_path or "").strip().replace("\\", "/")
        if raw.startswith("/") or (len(raw) >= 2 and raw[1] == ":"):
            raise FileSecurityError("Absolute paths are not allowed.")
        parts = [p for p in raw.split("/") if p != ""]
        if not parts:
            if allow_root:
                return self.root
            raise FileSecurityError("Path cannot be empty.")
        clean_parts = [_validate_segment(p) for p in parts]
        if clean_parts[0] == ".mypc_staging":
            raise FileSecurityError("Internal staging folder is protected.")
        candidate = (self.root.joinpath(*clean_parts)).resolve()
        try:
            candidate.relative_to(self.root)
        except ValueError as exc:
            raise FileSecurityError("Path escapes authorized shared folder.") from exc
        return candidate

    def list_dir(self, rel_path: str = "", search: str = "", sort: str = "name", desc: bool = False) -> dict[str, Any]:
        target = self.resolve_safe(rel_path, allow_root=True)
        if not target.exists() or not target.is_dir():
            raise FileNotFoundError("Folder not found.")
        needle = search.strip().lower()
        entries: list[dict[str, Any]] = []
        for entry in os.scandir(target):
            if entry.name == ".mypc_staging":
                continue
            if needle and needle not in entry.name.lower():
                continue
            try:
                st = entry.stat(follow_symlinks=False)
                is_dir = entry.is_dir(follow_symlinks=False)
                is_link = entry.is_symlink()
                if is_link:
                    continue
                mime, _ = mimetypes.guess_type(entry.name)
                rel = (Path(rel_path) / entry.name).as_posix().lstrip("/")
                entries.append(
                    {
                        "name": entry.name,
                        "path": rel,
                        "is_dir": is_dir,
                        "size": 0 if is_dir else int(st.st_size),
                        "modified": int(st.st_mtime),
                        "mime": "inode/directory" if is_dir else (mime or "application/octet-stream"),
                        "mod_id": f"{int(st.st_mtime_ns)}-{int(st.st_size)}",
                    }
                )
            except OSError:
                continue

        key_map = {
            "name": lambda e: (not e["is_dir"], e["name"].lower()),
            "size": lambda e: (not e["is_dir"], e["size"]),
            "modified": lambda e: (not e["is_dir"], e["modified"]),
            "type": lambda e: (not e["is_dir"], e["mime"].lower(), e["name"].lower()),
        }
        entries.sort(key=key_map.get(sort, key_map["name"]), reverse=desc)
        return {"path": rel_path.strip("/"), "root_name": self.root.name, "entries": entries}

    def mkdir(self, rel_path: str) -> dict[str, Any]:
        target = self.resolve_safe(rel_path, allow_root=False)
        if target.exists():
            raise FileConflictError("A file or folder with that name already exists.")
        target.mkdir(parents=False, exist_ok=False)
        return {"created": rel_path.strip("/")}

    def rename(self, rel_path: str, new_name: str) -> dict[str, Any]:
        src = self.resolve_safe(rel_path, allow_root=False)
        if not src.exists():
            raise FileNotFoundError("Item not found.")
        clean_new = _validate_segment(new_name.strip())
        dst = (src.parent / clean_new).resolve()
        dst.relative_to(self.root)
        if dst.exists():
            raise FileConflictError("Target name already exists. Overwrite prevented.")
        os.rename(src, dst)
        return {"from": rel_path, "to": dst.relative_to(self.root).as_posix()}

    def delete(self, rel_path: str, confirm_name: str) -> dict[str, Any]:
        target = self.resolve_safe(rel_path, allow_root=False)
        if not target.exists():
            raise FileNotFoundError("Item not found.")
        if confirm_name != target.name:
            raise FileSecurityError(f"Confirmation must match exact item name '{target.name}'.")
        if target.is_dir():
            if any(target.iterdir()):
                raise FileConflictError("Folder is not empty. Remove contents first.")
            target.rmdir()
        else:
            target.unlink()
        return {"deleted": rel_path}

    def file_info(self, rel_path: str) -> dict[str, Any]:
        target = self.resolve_safe(rel_path, allow_root=False)
        if not target.exists() or not target.is_file():
            raise FileNotFoundError("File not found.")
        st = target.stat()
        mime, _ = mimetypes.guess_type(target.name)
        return {
            "name": target.name,
            "path": target.relative_to(self.root).as_posix(),
            "size": int(st.st_size),
            "modified": int(st.st_mtime),
            "mod_id": f"{int(st.st_mtime_ns)}-{int(st.st_size)}",
            "mime": mime or "application/octet-stream",
        }

    def file_digest(self, rel_path: str) -> dict[str, Any]:
        target = self.resolve_safe(rel_path, allow_root=False)
        if not target.exists() or not target.is_file():
            raise FileNotFoundError("File not found.")
        return {"path": rel_path, "sha256": _sha256_file(target), "size": int(target.stat().st_size)}

    def read_chunk(self, rel_path: str, offset: int, length: int = CHUNK_SIZE) -> tuple[bytes, str, int, str]:
        target = self.resolve_safe(rel_path, allow_root=False)
        if not target.exists() or not target.is_file():
            raise FileNotFoundError("File not found.")
        st = target.stat()
        safe_offset = max(0, int(offset))
        safe_len = max(1, min(CHUNK_SIZE, int(length)))
        with target.open("rb") as fh:
            fh.seek(safe_offset)
            data = fh.read(safe_len)
        chunk_hash = hashlib.sha256(data).hexdigest()
        mod_id = f"{int(st.st_mtime_ns)}-{int(st.st_size)}"
        return data, chunk_hash, int(st.st_size), mod_id

    # ------------------------------------------------------------------
    # Chunked Resumable Uploads (SHA-256 verified)
    # ------------------------------------------------------------------

    def _upload_paths(self, upload_id: str) -> tuple[Path, Path]:
        if not UPLOAD_ID_RE.match(upload_id):
            raise FileSecurityError("Invalid upload ID format.")
        part = self.staging_dir / f"{upload_id}.part"
        meta = self.staging_dir / f"{upload_id}.json"
        return part, meta

    def upload_init(self, upload_id: str, rel_path: str, total_size: int) -> dict[str, Any]:
        target = self.resolve_safe(rel_path, allow_root=False)
        if target.exists():
            raise FileConflictError("File already exists. Refusing to overwrite.")
        if total_size < 0:
            raise FileSecurityError("Invalid file size.")
        part, meta_path = self._upload_paths(upload_id)
        with self._lock:
            if meta_path.exists():
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
                offset = part.stat().st_size if part.exists() else 0
                return {"upload_id": upload_id, "offset": offset, "total_size": meta["total_size"], "resumed": True}
            target.parent.mkdir(parents=True, exist_ok=True)
            part.touch()
            meta = {
                "upload_id": upload_id,
                "rel_path": target.relative_to(self.root).as_posix(),
                "total_size": int(total_size),
                "created_at": time.time(),
            }
            meta_path.write_text(json.dumps(meta), encoding="utf-8")
            return {"upload_id": upload_id, "offset": 0, "total_size": int(total_size), "resumed": False}

    def upload_status(self, upload_id: str) -> dict[str, Any]:
        part, meta_path = self._upload_paths(upload_id)
        if not meta_path.exists():
            return {"upload_id": upload_id, "exists": False, "offset": 0}
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        offset = part.stat().st_size if part.exists() else 0
        return {"upload_id": upload_id, "exists": True, "offset": offset, "total_size": meta["total_size"], "rel_path": meta["rel_path"]}

    def upload_chunk(self, upload_id: str, offset: int, data: bytes, expected_sha256: str) -> dict[str, Any]:
        if len(data) > MAX_CHUNK_BYTES:
            raise FileSecurityError("Chunk exceeds 1 MiB limit.")
        actual_hash = hashlib.sha256(data).hexdigest()
        if expected_sha256 and actual_hash.lower() != expected_sha256.lower():
            raise FileSecurityError("Chunk SHA-256 checksum mismatch.")
        part, meta_path = self._upload_paths(upload_id)
        with self._lock:
            if not meta_path.exists():
                raise FileNotFoundError("Upload session not found.")
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            current_size = part.stat().st_size if part.exists() else 0
            if offset != current_size:
                raise FileConflictError(f"Offset mismatch: expected {current_size}, got {offset}.")
            if offset + len(data) > int(meta["total_size"]):
                raise FileSecurityError("Upload exceeds declared total size.")
            with part.open("r+b" if part.exists() else "wb") as fh:
                fh.seek(offset)
                fh.write(data)
            new_offset = offset + len(data)
            return {"upload_id": upload_id, "offset": new_offset, "chunk_sha256": actual_hash}

    def upload_finish(self, upload_id: str, expected_total_sha256: str = "") -> dict[str, Any]:
        part, meta_path = self._upload_paths(upload_id)
        with self._lock:
            if not meta_path.exists() or not part.exists():
                raise FileNotFoundError("Upload session not found.")
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            actual_size = part.stat().st_size
            if actual_size != int(meta["total_size"]):
                raise FileConflictError(f"Incomplete upload: {actual_size}/{meta['total_size']} bytes.")
            digest = _sha256_file(part)
            if expected_total_sha256 and digest.lower() != expected_total_sha256.lower():
                raise FileSecurityError("Final file SHA-256 mismatch.")
            dest = self.resolve_safe(meta["rel_path"], allow_root=False)
            if dest.exists():
                raise FileConflictError("Destination file already exists. Refusing to overwrite.")
            dest.parent.mkdir(parents=True, exist_ok=True)
            os.replace(part, dest)
            meta_path.unlink(missing_ok=True)
            return {"path": meta["rel_path"], "size": actual_size, "sha256": digest}

    def upload_cancel(self, upload_id: str) -> dict[str, Any]:
        part, meta_path = self._upload_paths(upload_id)
        with self._lock:
            part.unlink(missing_ok=True)
            meta_path.unlink(missing_ok=True)
        return {"cancelled": upload_id}

    def iter_folder_files(self, rel_path: str) -> tuple[str, list[tuple[Path, str]]]:
        """Safely collect files inside an authorized folder for streamed ZIP download."""
        target = self.resolve_safe(rel_path, allow_root=True)
        if not target.exists() or not target.is_dir():
            raise FileNotFoundError("Folder not found.")
        files: list[tuple[Path, str]] = []
        max_files = 500
        for dirpath, dirnames, filenames in os.walk(target):
            dirnames[:] = [d for d in dirnames if d != ".mypc_staging"]
            dp = Path(dirpath)
            for name in filenames:
                if len(files) >= max_files:
                    break
                full = (dp / name).resolve()
                if full.is_symlink():
                    continue
                try:
                    full.relative_to(self.root)
                except ValueError:
                    continue
                arc = full.relative_to(target).as_posix()
                files.append((full, arc))
            if len(files) >= max_files:
                break
        label = (target.name or "shared")
        return label, files
