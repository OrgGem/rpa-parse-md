"""In-memory unlocker for password-protected PDF and Office files (DOCX, XLSX, PPTX, DOC, XLS, PPT)."""

import io
from pathlib import Path
from typing import Optional

import msoffcrypto
import pymupdf
from msoffcrypto.exceptions import DecryptionError, FileFormatError, InvalidKeyError, ParseError

_OFFICE_EXTS = {".docx", ".xlsx", ".pptx", ".doc", ".xls", ".ppt"}


class PasswordRequiredError(ValueError):
    """Raised when an input file is password-protected and no password was provided."""


class InvalidFilePasswordError(ValueError):
    """Raised when the provided password fails to unlock a password-protected file."""


def _unlock_pdf(data: bytes, password: Optional[str]) -> tuple[bytes, bool]:
    doc = pymupdf.open(stream=data, filetype="pdf")
    try:
        if not doc.needs_pass:
            return data, False
        if password is None:
            raise PasswordRequiredError("PDF file is password-protected; provide encrypted_password")
        if not doc.authenticate(password):
            raise InvalidFilePasswordError("Incorrect password for encrypted PDF")
        return doc.tobytes(encryption=pymupdf.PDF_ENCRYPT_NONE), True
    finally:
        doc.close()


def _unlock_office(data: bytes, ext: str, password: Optional[str]) -> tuple[bytes, bool]:
    try:
        office = msoffcrypto.OfficeFile(io.BytesIO(data))
        encrypted = office.is_encrypted()
    except (FileFormatError, ParseError, OSError):
        return data, False

    if not encrypted:
        return data, False

    if password is None:
        raise PasswordRequiredError(
            f"{ext.lstrip('.').upper()} file is password-protected; provide encrypted_password"
        )

    out = io.BytesIO()
    try:
        office.load_key(password=password, verify_password=True)
        office.decrypt(out)
    except (InvalidKeyError, DecryptionError) as exc:
        raise InvalidFilePasswordError(f"Incorrect password for encrypted {ext.lstrip('.').upper()} file") from exc
    return out.getvalue(), True


def unlock_document_bytes(
    data: bytes,
    filename: str,
    password: Optional[str] = None,
) -> tuple[bytes, bool]:
    """Unlock a password-protected PDF or Office file in memory.

    Returns `(unlocked_bytes, was_encrypted)`. Non-encrypted files pass through unchanged.
    """
    ext = Path(filename).suffix.lower()
    if ext == ".pdf":
        return _unlock_pdf(data, password)
    if ext in _OFFICE_EXTS:
        return _unlock_office(data, ext, password)
    return data, False
