"""Encrypt Twitch OAuth / webhook secrets at rest (AES-256-GCM; Fernet v1 readable)."""
from __future__ import annotations

import base64
import hashlib
import logging
import os
import secrets

from cryptography.exceptions import InvalidTag
from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

logger = logging.getLogger(__name__)

_PREFIX_V1 = "enc:v1:"
_PREFIX_V2 = "enc:v2:"
_NONCE_LEN = 12


def _raw_key() -> bytes:
    """32-byte key material from TOKEN_ENCRYPTION_KEY or HKDF(TELEGRAM_BOT_TOKEN)."""
    raw = (os.getenv("TOKEN_ENCRYPTION_KEY") or "").strip()
    if raw:
        try:
            decoded = base64.urlsafe_b64decode(raw.encode("ascii"))
            if len(decoded) == 32:
                return decoded
        except (ValueError, TypeError):
            pass
        return hashlib.sha256(raw.encode("utf-8")).digest()
    bot_token = (os.getenv("TELEGRAM_BOT_TOKEN") or "").encode("utf-8")
    if not bot_token:
        raise RuntimeError("TELEGRAM_BOT_TOKEN required to encrypt Twitch tokens")
    return HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=b"twitch-telegram-bot-sync-v1",
        info=b"twitch-refresh-token",
    ).derive(bot_token)


def _fernet() -> Fernet:
    """Legacy Fernet (AES-128) for decrypting enc:v1: blobs."""
    return Fernet(base64.urlsafe_b64encode(_raw_key()))


def _aesgcm() -> AESGCM:
    return AESGCM(_raw_key())


def is_encrypted_secret(stored: str) -> bool:
    """True when value is already ciphertext (v1 Fernet or v2 AES-GCM)."""
    return bool(stored) and (
        stored.startswith(_PREFIX_V1) or stored.startswith(_PREFIX_V2)
    )


def encrypt_secret(plaintext: str) -> str:
    """Encrypt plaintext to enc:v2: (AES-256-GCM). Empty stays empty."""
    if not plaintext:
        return ""
    if plaintext.startswith(_PREFIX_V2):
        return plaintext
    nonce = secrets.token_bytes(_NONCE_LEN)
    ct = _aesgcm().encrypt(nonce, plaintext.encode("utf-8"), None)
    blob = base64.urlsafe_b64encode(nonce + ct).decode("ascii")
    return _PREFIX_V2 + blob


def ensure_encrypted(stored: str) -> str:
    """Normalize to enc:v2:. Pass through v2; rewrap v1; encrypt plaintext."""
    if not stored:
        return ""
    if stored.startswith(_PREFIX_V2):
        return stored
    if stored.startswith(_PREFIX_V1):
        plain = try_decrypt_secret(stored)
        if plain is None:
            return stored
        if not plain:
            return ""
        return encrypt_secret(plain)
    return encrypt_secret(stored)


def try_decrypt_secret(stored: str) -> str | None:
    """Decrypt at-rest secret.

    Returns plaintext, legacy plaintext as-is, or '' for empty input.
    Returns None when ciphertext cannot be decrypted (wrong key / corrupt) —
    callers should treat that as needs_reauth, not crash the job.
    """
    if not stored:
        return ""
    if stored.startswith(_PREFIX_V2):
        return _decrypt_v2(stored[len(_PREFIX_V2) :])
    if stored.startswith(_PREFIX_V1):
        return _decrypt_v1(stored[len(_PREFIX_V1) :])
    # Legacy plaintext — returned as-is; re-encrypted on next write.
    return stored


def _decrypt_v2(blob_b64: str) -> str | None:
    try:
        raw = base64.urlsafe_b64decode(blob_b64.encode("ascii"))
    except (ValueError, TypeError):
        logger.warning(
            "Failed to decrypt secret (v2 base64); "
            "caller should clear ciphertext and mark needs_reauth"
        )
        return None
    if len(raw) <= _NONCE_LEN:
        logger.warning(
            "Failed to decrypt secret (v2 short blob); "
            "caller should clear ciphertext and mark needs_reauth"
        )
        return None
    nonce, ct = raw[:_NONCE_LEN], raw[_NONCE_LEN:]
    try:
        return _aesgcm().decrypt(nonce, ct, None).decode("utf-8")
    except (InvalidTag, ValueError, TypeError, UnicodeDecodeError):
        logger.warning(
            "Failed to decrypt secret (v2 AES-GCM); "
            "caller should clear ciphertext and mark needs_reauth"
        )
        return None


def _decrypt_v1(blob: str) -> str | None:
    try:
        return _fernet().decrypt(blob.encode("ascii")).decode("utf-8")
    except InvalidToken:
        logger.warning(
            "Failed to decrypt Twitch token (InvalidToken); "
            "caller should clear ciphertext and mark needs_reauth"
        )
        return None


def decrypt_secret(stored: str) -> str:
    """Decrypt; undecryptable ciphertext becomes '' (does not raise)."""
    plain = try_decrypt_secret(stored)
    return "" if plain is None else plain
