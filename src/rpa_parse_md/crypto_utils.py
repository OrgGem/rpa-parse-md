"""Shared-ENV password decryption (AES-256-GCM & Fernet) for cross-environment encrypted file passwords."""

import base64
import hashlib
import os
from typing import Optional

from cryptography.exceptions import InvalidTag
from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

ENV_PASSWORD_KEY = "PASSWORD_ENCRYPTION_KEY"


class PasswordConfigError(Exception):
    """Raised when encrypted_password is sent but PASSWORD_ENCRYPTION_KEY is not configured."""


class PasswordDecryptError(ValueError):
    """Raised when encrypted_password cannot be decrypted with the shared key."""


def get_password_encryption_key() -> Optional[str]:
    val = os.environ.get(ENV_PASSWORD_KEY, "").strip()
    return val or None


def derive_aes256_key(secret: str) -> bytes:
    """Derive a deterministic 32-byte AES-256 key identically across languages.

    - 64-character hex string -> decoded directly as 32 raw bytes.
    - Any other secret string -> SHA-256(secret.encode('utf-8')) (32 bytes).
    """
    cleaned = secret.strip()
    if len(cleaned) == 64:
        try:
            raw = bytes.fromhex(cleaned)
            if len(raw) == 32:
                return raw
        except ValueError:
            pass
    return hashlib.sha256(cleaned.encode("utf-8")).digest()


def _b64_decode_any(data: str) -> bytes:
    """Decode standard or URL-safe base64, tolerating missing '=' padding."""
    s = data.strip().replace("-", "+").replace("_", "/")
    pad = (-len(s)) % 4
    if pad:
        s += "=" * pad
    return base64.b64decode(s, validate=True)


def encrypt_password(plaintext: str, secret: str) -> str:
    """Encrypt a plaintext password using packed AES-256-GCM: urlsafe_b64(nonce_12 || ciphertext || tag_16)."""
    key = derive_aes256_key(secret)
    nonce = os.urandom(12)
    ct_and_tag = AESGCM(key).encrypt(nonce, plaintext.encode("utf-8"), None)
    return base64.urlsafe_b64encode(nonce + ct_and_tag).decode("ascii")


def _try_decrypt_fernet(token: str, secret: str) -> str:
    candidates: list[bytes] = []
    # 1) If secret itself is already a standard 44-char Fernet key
    raw_secret = secret.strip().encode("ascii", errors="ignore")
    if len(raw_secret) == 44:
        candidates.append(raw_secret)
    # 2) Derived 32-byte key encoded as urlsafe base64
    candidates.append(base64.urlsafe_b64encode(derive_aes256_key(secret)))

    for k in candidates:
        try:
            f = Fernet(k)
            return f.decrypt(token.encode("ascii")).decode("utf-8")
        except (ValueError, InvalidToken):
            continue
    raise PasswordDecryptError("Failed to decrypt Fernet encrypted_password")


def decrypt_password(encrypted_token: str, secret: Optional[str] = None) -> str:
    """Decrypt an encrypted_password using the shared PASSWORD_ENCRYPTION_KEY.

    Supported formats:
      1. Packed AES-256-GCM (default): base64/base64url(nonce_12 || ciphertext || tag_16)
         (optional 'aes256gcm:' prefix)
      2. Dot-separated AES-256-GCM (easy in Node.js): <b64(nonce_12)>.<b64(ciphertext)>.<b64(tag_16)>
         (optional 'aes256gcm:' prefix)
      3. Fernet token: 'gAAAAA...' or 'fernet:<token>'
    """
    key_str = (secret if secret is not None else get_password_encryption_key())
    if not key_str or not key_str.strip():
        raise PasswordConfigError(
            f"Password decryption is not configured. Set {ENV_PASSWORD_KEY} to accept encrypted_password."
        )

    tok = encrypted_token.strip()
    if not tok:
        raise PasswordDecryptError("encrypted_password must not be empty")

    # Explicit or auto-detected Fernet token
    if tok.startswith("fernet:"):
        return _try_decrypt_fernet(tok[len("fernet:") :].strip(), key_str)
    if tok.startswith("gAAAAA") and "." not in tok:
        try:
            return _try_decrypt_fernet(tok, key_str)
        except PasswordDecryptError:
            pass  # Fall through to AES-GCM just in case

    if tok.startswith("aes256gcm:"):
        tok = tok[len("aes256gcm:") :].strip()

    aes_key = derive_aes256_key(key_str)
    aesgcm = AESGCM(aes_key)

    try:
        if tok.count(".") == 2:
            b_nonce, b_ct, b_tag = tok.split(".")
            nonce = _b64_decode_any(b_nonce)
            ct = _b64_decode_any(b_ct)
            tag = _b64_decode_any(b_tag)
            if len(nonce) != 12 or len(tag) != 16:
                raise PasswordDecryptError("Invalid AES-256-GCM nonce/tag length")
            plain = aesgcm.decrypt(nonce, ct + tag, None)
        else:
            raw = _b64_decode_any(tok)
            if len(raw) < 12 + 16:
                raise PasswordDecryptError("Encrypted payload too short for AES-256-GCM")
            nonce, ct_and_tag = raw[:12], raw[12:]
            plain = aesgcm.decrypt(nonce, ct_and_tag, None)
        return plain.decode("utf-8")
    except PasswordDecryptError:
        raise
    except (InvalidTag, ValueError, UnicodeDecodeError) as exc:
        raise PasswordDecryptError("Invalid or corrupted encrypted_password") from exc
