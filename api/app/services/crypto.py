"""Cryptographic helpers for phones, PINs, admin passwords, and session tokens.

Formats strictly match api/app/seed.py so seeded demo accounts and runtime
operations interoperate seamlessly:
- Phone lookup: HMAC-SHA256(PHONE_HMAC_KEY, phone) -> 32-byte digest
- Phone/data storage: AES-256-GCM with 12-byte random nonce prefix using DATA_ENC_KEY
- Coach PIN: HMAC-SHA256(PIN_PEPPER, pin).hexdigest() -> Argon2id
- Admin password: Argon2id
- Session token: 32 random bytes (URL-safe base64); DB stores SHA-256 digest only
"""

from __future__ import annotations

import hashlib
import hmac
import os
import secrets
from functools import lru_cache

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

_PASSWORD_HASHER = PasswordHasher()
_GCM_NONCE_LEN = 12
_GCM_TAG_LEN = 16


@lru_cache(maxsize=1)
def _get_dummy_argon2_hash() -> str:
    """Lazily compute a valid Argon2id hash once for timing equalization."""
    return _PASSWORD_HASHER.hash("0" * 64)


def compute_phone_hmac(phone: str, phone_hmac_key: str) -> bytes:
    """Compute HMAC-SHA256 digest of a phone number for lookup."""
    return hmac.new(
        phone_hmac_key.encode("utf-8"),
        phone.encode("utf-8"),
        hashlib.sha256,
    ).digest()


def hash_identifier(identifier: str, key: str) -> bytes:
    """Compute HMAC-SHA256 digest for rate-limit identifier storage."""
    return hmac.new(
        key.encode("utf-8"),
        identifier.encode("utf-8"),
        hashlib.sha256,
    ).digest()


def encrypt_bytes(plaintext: bytes, data_enc_key_bytes: bytes) -> bytes:
    """Encrypt arbitrary bytes with AES-256-GCM (12-byte random nonce prefix)."""
    nonce = os.urandom(_GCM_NONCE_LEN)
    ciphertext = AESGCM(data_enc_key_bytes).encrypt(nonce, plaintext, None)
    return nonce + ciphertext


def decrypt_bytes(ciphertext: bytes, data_enc_key_bytes: bytes) -> bytes:
    """Decrypt bytes produced by encrypt_bytes."""
    if len(ciphertext) < _GCM_NONCE_LEN + _GCM_TAG_LEN:
        raise ValueError("密文长度无效")
    nonce = ciphertext[:_GCM_NONCE_LEN]
    body = ciphertext[_GCM_NONCE_LEN:]
    return AESGCM(data_enc_key_bytes).decrypt(nonce, body, None)


def encrypt_phone(phone: str, data_enc_key_bytes: bytes) -> bytes:
    """Encrypt a plaintext phone string with AES-256-GCM."""
    return encrypt_bytes(phone.encode("utf-8"), data_enc_key_bytes)


def decrypt_phone(phone_enc: bytes, data_enc_key_bytes: bytes) -> str:
    """Decrypt an AES-256-GCM encrypted phone string."""
    return decrypt_bytes(phone_enc, data_enc_key_bytes).decode("utf-8")


def mask_phone(phone: str) -> str:
    """Mask a phone number as 138****1234 per R-09."""
    cleaned = phone.strip()
    if len(cleaned) >= 7:
        return f"{cleaned[:3]}****{cleaned[-4:]}"
    if len(cleaned) >= 4:
        return f"***{cleaned[-4:]}"
    return "****"


def mask_encrypted_phone(phone_enc: bytes | None, data_enc_key_bytes: bytes) -> str | None:
    """Decrypt and mask an encrypted phone number, returning None if absent."""
    if phone_enc is None:
        return None
    return mask_phone(decrypt_phone(phone_enc, data_enc_key_bytes))


def _pepper_pin(pin: str, pin_pepper: str) -> str:
    return hmac.new(
        pin_pepper.encode("utf-8"),
        pin.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def hash_pin(pin: str, pin_pepper: str) -> str:
    """Hash a 6-digit PIN with HMAC-SHA256(pepper) followed by Argon2id."""
    return _PASSWORD_HASHER.hash(_pepper_pin(pin, pin_pepper))


def verify_pin(pin: str, pin_hash: str, pin_pepper: str) -> bool:
    """Verify a PIN against a stored Argon2id(HMAC-SHA256(pepper, pin)) hash."""
    peppered = _pepper_pin(pin, pin_pepper)
    try:
        return _PASSWORD_HASHER.verify(pin_hash, peppered)
    except (VerifyMismatchError, InvalidHashError, VerificationError):
        return False


def verify_dummy_pin(pin: str, pin_pepper: str) -> bool:
    """Run a dummy HMAC + Argon2id verification to equalize response timing."""
    peppered = _pepper_pin(pin, pin_pepper)
    try:
        _PASSWORD_HASHER.verify(_get_dummy_argon2_hash(), peppered)
    except (VerifyMismatchError, InvalidHashError, VerificationError):
        pass
    return False


def hash_password(password: str) -> str:
    """Hash an admin password with Argon2id."""
    return _PASSWORD_HASHER.hash(password)


def verify_password(password: str, password_hash: str) -> bool:
    """Verify an admin password against a stored Argon2id hash."""
    try:
        return _PASSWORD_HASHER.verify(password_hash, password)
    except (VerifyMismatchError, InvalidHashError, VerificationError):
        return False


def verify_dummy_password(password: str) -> bool:
    """Run a dummy Argon2id verification for admin login timing equalization."""
    try:
        _PASSWORD_HASHER.verify(_get_dummy_argon2_hash(), password)
    except (VerifyMismatchError, InvalidHashError, VerificationError):
        pass
    return False


def generate_session_token() -> str:
    """Generate a cryptographically secure 32-byte random session token."""
    return secrets.token_urlsafe(32)


def hash_token(token: str) -> bytes:
    """Compute SHA-256 digest of a session token for database storage."""
    return hashlib.sha256(token.encode("utf-8")).digest()
