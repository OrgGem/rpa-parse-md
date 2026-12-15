"""Safe in-memory archive extractor for ZIP (ZipCrypto + AES-256) and 7Z (including encrypted headers)."""

import io
import json
import lzma
import mimetypes
import os
import re
import struct
import time
import zlib
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

import py7zr
import py7zr.exceptions
import py7zr.io
import pyzipper

from .assets import OutputArtifact
from .unlocker import InvalidFilePasswordError, PasswordRequiredError

DEFAULT_ARCHIVE_MAX_FILES = 500
DEFAULT_ARCHIVE_MAX_TOTAL_BYTES = 200 * 1024 * 1024  # 200 MB uncompressed

_EXTRA_MIME = {
    ".md": "text/markdown; charset=utf-8",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    ".doc": "application/msword",
    ".xls": "application/vnd.ms-excel",
    ".ppt": "application/vnd.ms-powerpoint",
    ".7z": "application/x-7z-compressed",
}


@dataclass
class ArchiveResult:
    filename: str
    archive_type: str
    password_used: bool
    file_count: int
    total_bytes: int
    elapsed_ms: float
    artifacts: list[OutputArtifact]


def _archive_limits_from_env() -> tuple[int, int]:
    raw_files = os.environ.get("ARCHIVE_MAX_FILES", "").strip()
    raw_bytes = os.environ.get("ARCHIVE_MAX_TOTAL_BYTES", "").strip()
    max_files = max(1, int(raw_files)) if raw_files else DEFAULT_ARCHIVE_MAX_FILES
    max_bytes = max(1, int(raw_bytes)) if raw_bytes else DEFAULT_ARCHIVE_MAX_TOTAL_BYTES
    return max_files, max_bytes


def _guess_content_type(path_str: str) -> str:
    ext = Path(path_str).suffix.lower()
    if ext in _EXTRA_MIME:
        return _EXTRA_MIME[ext]
    mime, _ = mimetypes.guess_type(path_str)
    return mime or "application/octet-stream"


def _sanitize_member_path(raw_path: str) -> Optional[str]:
    """Normalize archive member path and prevent Zip Slip traversal."""
    normalized = raw_path.replace("\\", "/").strip()
    # Strip Windows drive letters like 'C:/...'
    normalized = re.sub(r"^[A-Za-z]:", "", normalized)
    parts: list[str] = []
    for seg in normalized.split("/"):
        seg = seg.strip()
        if not seg or seg in (".", ".."):
            continue
        parts.append(seg)
    if not parts:
        return None
    return "/".join(parts)


def _dedupe_path(clean_path: str, used: set[str]) -> str:
    if clean_path not in used:
        used.add(clean_path)
        return clean_path
    p = Path(clean_path)
    parent = "" if str(p.parent) == "." else f"{p.parent.as_posix()}/"
    idx = 2
    while True:
        cand = f"{parent}{p.stem}_{idx}{p.suffix}"
        if cand not in used:
            used.add(cand)
            return cand
        idx += 1


def _detect_archive_type(data: bytes, filename: str) -> str:
    ext = Path(filename).suffix.lower()
    if ext == ".zip":
        return "zip"
    if ext == ".7z":
        return "7z"
    if data.startswith(b"7z\xbc\xaf\x27\x1c"):
        return "7z"
    if data.startswith((b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08")):
        return "zip"
    raise ValueError(f"Unsupported archive format for {filename!r} (supported: .zip, .7z)")


def _extract_zip(
    data: bytes,
    password: Optional[str],
    max_files: int,
    max_total_bytes: int,
) -> tuple[bool, list[tuple[str, bytes]]]:
    pwd_bytes = password.encode("utf-8") if password is not None else None
    password_used = False
    extracted: list[tuple[str, bytes]] = []
    used_paths: set[str] = set()
    total_read = 0

    try:
        zf_cm = pyzipper.AESZipFile(io.BytesIO(data), "r")
    except pyzipper.BadZipFile as exc:
        raise ValueError(f"Invalid or corrupted ZIP archive: {exc}") from exc

    with zf_cm as zf:
        infos = [info for info in zf.infolist() if not info.is_dir()]
        if len(infos) > max_files:
            raise ValueError(f"Archive contains {len(infos)} files, exceeding ARCHIVE_MAX_FILES={max_files}")

        declared_total = sum(max(0, info.file_size) for info in infos)
        if declared_total > max_total_bytes:
            raise ValueError(
                f"Archive uncompressed size ({declared_total} bytes) exceeds ARCHIVE_MAX_TOTAL_BYTES={max_total_bytes}"
            )

        for info in infos:
            clean = _sanitize_member_path(info.filename)
            if clean is None:
                continue
            is_encrypted = bool(info.flag_bits & 0x1)
            if is_encrypted:
                if pwd_bytes is None:
                    raise PasswordRequiredError("ZIP archive is password-protected; provide encrypted_password")
                password_used = True

            remaining = max_total_bytes - total_read
            try:
                with zf.open(info, "r", pwd=pwd_bytes) as member_stream:
                    buf = bytearray()
                    while True:
                        chunk = member_stream.read(min(65536, remaining + 1))
                        if not chunk:
                            break
                        buf.extend(chunk)
                        if len(buf) > remaining:
                            raise ValueError(
                                f"Archive exceeds ARCHIVE_MAX_TOTAL_BYTES={max_total_bytes} during decompression"
                            )
                    content = bytes(buf)
            except (PasswordRequiredError, ValueError):
                raise
            except (RuntimeError, pyzipper.BadZipFile, zlib.error) as exc:
                if is_encrypted:
                    raise InvalidFilePasswordError("Incorrect password for encrypted ZIP archive") from exc
                raise ValueError(f"Failed to extract ZIP entry {info.filename!r}: {exc}") from exc

            total_read += len(content)
            rel_path = _dedupe_path(clean, used_paths)
            extracted.append((rel_path, content))

    return password_used, extracted


def _is_7z_encrypted(data: bytes) -> bool:
    """Check if a 7Z archive requires a password (either encrypted header or encrypted body)."""
    try:
        with py7zr.SevenZipFile(io.BytesIO(data), mode="r", password=None) as zf:
            return bool(zf.needs_password())
    except py7zr.exceptions.PasswordRequired:
        return True
    except Exception:
        return False


def _extract_7z(
    data: bytes,
    password: Optional[str],
    max_files: int,
    max_total_bytes: int,
) -> tuple[bool, list[tuple[str, bytes]]]:
    extracted: list[tuple[str, bytes]] = []
    used_paths: set[str] = set()
    password_used = False

    try:
        with py7zr.SevenZipFile(io.BytesIO(data), mode="r", password=password) as zf:
            needs_pw = bool(zf.needs_password())
            if needs_pw:
                if password is None:
                    raise PasswordRequiredError("7Z archive is password-protected; provide encrypted_password")
                password_used = True

            file_infos = [fi for fi in zf.list() if not fi.is_directory]
            if len(file_infos) > max_files:
                raise ValueError(
                    f"Archive contains {len(file_infos)} files, exceeding ARCHIVE_MAX_FILES={max_files}"
                )

            declared_total = sum(max(0, fi.uncompressed) for fi in file_infos)
            if declared_total > max_total_bytes:
                raise ValueError(
                    f"Archive uncompressed size ({declared_total} bytes) exceeds ARCHIVE_MAX_TOTAL_BYTES={max_total_bytes}"
                )

            if not file_infos:
                return password_used, []

            factory = py7zr.io.BytesIOFactory(limit=max_total_bytes)
            targets = [fi.filename for fi in file_infos]
            zf.extract(targets=targets, factory=factory)

            total_read = 0
            for fi in file_infos:
                clean = _sanitize_member_path(fi.filename)
                if clean is None:
                    continue
                product = factory.products.get(fi.filename)
                content = product.read() if product is not None else b""
                total_read += len(content)
                if total_read > max_total_bytes:
                    raise ValueError(
                        f"Archive exceeds ARCHIVE_MAX_TOTAL_BYTES={max_total_bytes} during decompression"
                    )
                rel_path = _dedupe_path(clean, used_paths)
                extracted.append((rel_path, content))

    except (PasswordRequiredError, InvalidFilePasswordError):
        raise
    except py7zr.exceptions.PasswordRequired as exc:
        raise PasswordRequiredError("7Z archive is password-protected; provide encrypted_password") from exc
    except (py7zr.io.BufferOverflow, py7zr.exceptions.DecompressionBombError) as exc:
        raise ValueError(f"Archive exceeds maximum uncompressed size limit ({max_total_bytes} bytes)") from exc
    except (
        lzma.LZMAError,
        py7zr.exceptions.Bad7zFile,
        py7zr.exceptions.CrcError,
        py7zr.exceptions.DecompressionError,
        TypeError,
        ValueError,
        KeyError,
        IndexError,
        struct.error,
        EOFError,
    ) as exc:
        # When header or payload encryption is enabled, wrong passwords often raise LZMAError / TypeError / Bad7zFile
        if password is not None and _is_7z_encrypted(data):
            raise InvalidFilePasswordError("Incorrect password for encrypted 7Z archive") from exc
        if isinstance(exc, ValueError):
            raise
        raise ValueError(f"Failed to extract 7Z archive: {exc}") from exc

    return password_used, extracted


def extract_archive_bytes(
    data: bytes,
    filename: str,
    password: Optional[str] = None,
    max_files: Optional[int] = None,
    max_total_bytes: Optional[int] = None,
) -> ArchiveResult:
    """Extract all files from a .zip or .7z archive in memory (supporting optional password)."""
    t0 = time.perf_counter()
    env_max_files, env_max_bytes = _archive_limits_from_env()
    limit_files = env_max_files if max_files is None else max_files
    limit_bytes = env_max_bytes if max_total_bytes is None else max_total_bytes

    archive_type = _detect_archive_type(data, filename)
    if archive_type == "zip":
        password_used, members = _extract_zip(data, password, limit_files, limit_bytes)
    else:
        password_used, members = _extract_7z(data, password, limit_files, limit_bytes)

    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    total_bytes = sum(len(content) for _, content in members)

    file_artifacts: list[OutputArtifact] = []
    manifest_files: list[dict] = []
    for rel_path, content in members:
        art_name = f"files/{rel_path}"
        ctype = _guess_content_type(rel_path)
        file_artifacts.append(OutputArtifact(name=art_name, content_type=ctype, data=content))
        manifest_files.append(
            {
                "name": art_name,
                "archive_path": rel_path,
                "content_type": ctype,
                "size_bytes": len(content),
            }
        )

    manifest = OutputArtifact(
        name="manifest.json",
        content_type="application/json; charset=utf-8",
        data=json.dumps(
            {
                "filename": os.path.basename(filename),
                "archive_type": archive_type,
                "password_used": password_used,
                "file_count": len(file_artifacts),
                "total_bytes": total_bytes,
                "elapsed_ms": elapsed_ms,
                "files": manifest_files,
            },
            ensure_ascii=False,
            indent=2,
        ).encode("utf-8"),
    )

    return ArchiveResult(
        filename=os.path.basename(filename),
        archive_type=archive_type,
        password_used=password_used,
        file_count=len(file_artifacts),
        total_bytes=total_bytes,
        elapsed_ms=elapsed_ms,
        artifacts=[manifest, *file_artifacts],
    )
