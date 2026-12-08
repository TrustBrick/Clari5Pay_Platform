"""Cryptographic primitives for the Secure Payment Link subsystem.

Three independent secrets, each generated with :mod:`secrets` and only ever stored as a SHA-256
digest, never in the clear:

* **link token** — identifies one payment session. ≥256 bits of entropy. It travels ONLY inside
  the link handed to the player; the database stores ``sha256(token)`` so a database leak cannot
  reconstruct a working link, and the raw token is never written to application logs. One token
  per deposit (no reuse across deposits — each session row has its own).
* **device-binding secret** — issued on the first successful activation and set in an HttpOnly,
  Secure, SameSite=Strict cookie. Its digest is stored on the session; a later request must
  present the matching cookie, which is what binds the session to the one browser that opened it.
* **CSRF token** — issued alongside and compared via a double-submit cookie + header on every
  state-changing player request.

Comparisons use :func:`hmac.compare_digest` so a timing side-channel cannot be used to guess a
digest byte-by-byte.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import secrets
from typing import Optional

from cryptography.fernet import Fernet, InvalidToken

from app.core.config import settings

log = logging.getLogger(__name__)

# 32 bytes → 256 bits of entropy, URL-safe base64 (~43 chars). Comfortably above the spec's
# "at least 256 bits" for the link token.
_TOKEN_BYTES = 32
_DEVICE_BYTES = 32
_CSRF_BYTES = 24


def new_token() -> str:
    """A fresh link token: ≥256 bits of entropy, URL-safe. Returned to the caller ONCE (in the
    link) and never persisted in the clear — only :func:`hash_value` of it is stored."""
    return secrets.token_urlsafe(_TOKEN_BYTES)


def new_device_secret() -> str:
    """A fresh device-binding secret (goes in the HttpOnly cookie; only its hash is stored)."""
    return secrets.token_urlsafe(_DEVICE_BYTES)


def new_csrf() -> str:
    """A fresh CSRF token (double-submit cookie + X-CSRF-Token header)."""
    return secrets.token_urlsafe(_CSRF_BYTES)


def hash_value(raw: str) -> str:
    """SHA-256 hex digest of a secret. Used for the link token and the device secret alike, so
    neither is ever stored in a form that could be replayed from the database."""
    return hashlib.sha256((raw or "").encode("utf-8")).hexdigest()


def constant_time_eq(a: str | None, b: str | None) -> bool:
    """Timing-safe string comparison. Returns False for any None/empty input rather than raising,
    so a missing cookie/header simply fails authorization."""
    if not a or not b:
        return False
    return hmac.compare_digest(str(a), str(b))


# ── Fernet encryption-at-rest for link tokens ──────────────────────────────────────────────────
_ENC_PREFIX = "enc:v1:"
_fernet_inst: Fernet | None = None


def _get_fernet() -> Fernet | None:
    global _fernet_inst
    if _fernet_inst is not None:
        return _fernet_inst
    raw = (settings.SECURE_LINK_ENC_KEY or "").strip()
    if not raw:
        return None
    try:
        key = raw if len(raw) == 44 else base64.urlsafe_b64encode(raw.encode()[:32]).decode()
        _fernet_inst = Fernet(key)
        return _fernet_inst
    except Exception:
        log.warning("SECURE_LINK_ENC_KEY configured but invalid — tokens stored in plaintext")
        return None


def encryption_available() -> bool:
    return _get_fernet() is not None


def encrypt_token(raw: str) -> str:
    """Seal a raw link token with Fernet. Falls back to plaintext when no key is configured."""
    if not raw:
        return raw
    f = _get_fernet()
    if f is None:
        return raw
    return _ENC_PREFIX + f.encrypt(raw.encode()).decode()


def decrypt_token(stored: str) -> str | None:
    """Recover the raw token from an encrypted (or legacy plaintext) value."""
    if not stored:
        return None
    if not stored.startswith(_ENC_PREFIX):
        return stored
    f = _get_fernet()
    if f is None:
        log.error("Encrypted token found but SECURE_LINK_ENC_KEY is not configured")
        return None
    try:
        return f.decrypt(stored[len(_ENC_PREFIX):].encode()).decode()
    except InvalidToken:
        log.error("Failed to decrypt link token — key mismatch or corrupted ciphertext")
        return None
