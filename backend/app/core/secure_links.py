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

import hashlib
import hmac
import logging
import secrets
from typing import Optional

from cryptography.fernet import Fernet, InvalidToken

from app.core.config import settings

logger = logging.getLogger(__name__)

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


# ── Recoverable-token encryption (authenticated, at-rest) ────────────────────────────────────────
# The SHA-256 ``token_hash`` is and stays the authoritative lookup key. Separately, the session
# keeps a RECOVERABLE copy of the raw token so an authorized merchant/Admin can re-copy the payment
# URL. That copy must not sit in the database in the clear. It is sealed here with Fernet
# (authenticated encryption: AES-128-CBC + HMAC-SHA256) under a key supplied via the environment
# (``SECURE_LINK_ENC_KEY``) and never stored in PostgreSQL. Raw tokens and ciphertext are never
# logged. A legacy plaintext row (written before this change, or in a keyless dev/test environment)
# carries no prefix and is read back verbatim — no destructive migration is required.
_ENC_PREFIX = "enc:v1:"


def _fernet() -> Optional[Fernet]:
    """Build the Fernet cipher from the configured key, or None when no (or a malformed) key is set.
    Read at call time so a rotated key / test monkeypatch takes effect without a restart."""
    key = (settings.SECURE_LINK_ENC_KEY or "").strip()
    if not key:
        return None
    try:
        return Fernet(key.encode("utf-8"))
    except (ValueError, TypeError):
        # A malformed key is a configuration error, not a per-request failure: log WITHOUT the key
        # and let callers treat encryption as unavailable.
        logger.error("SECURE_LINK_ENC_KEY is set but is not a valid Fernet key; "
                     "recoverable link tokens cannot be sealed/opened.")
        return None


def encryption_available() -> bool:
    """True when a usable encryption key is configured (recoverable tokens are sealed at rest)."""
    return _fernet() is not None


def encrypt_token(raw: str) -> str:
    """Return the value to STORE for a raw link token.

    With a key configured the token is sealed with authenticated encryption and ``_ENC_PREFIX``-
    tagged. With no key it is returned unchanged (legacy/dev behaviour) — a real deployment that
    enables the feature MUST set the key (enforced at startup for protected environments), so no new
    plaintext token is written there. The raw token is never logged."""
    f = _fernet()
    if f is None or not raw:
        return raw
    return _ENC_PREFIX + f.encrypt(raw.encode("utf-8")).decode("ascii")


def decrypt_token(stored: Optional[str]) -> Optional[str]:
    """Recover the raw link token from its stored form, for an AUTHORIZED merchant/Admin path only.

    Returns None for an empty value. An un-prefixed value is a legacy plaintext row and is returned
    verbatim (back-compat). A prefixed value is Fernet-decrypted; on a missing/incorrect key or
    invalid/forged ciphertext this returns None — it never raises to the caller and never
    regenerates a token (a dead recoverable copy surfaces as "no link", prompting an Admin reissue).
    Ciphertext and raw tokens are never logged."""
    if not stored:
        return None
    if not stored.startswith(_ENC_PREFIX):
        return stored  # legacy plaintext row — no destructive migration
    f = _fernet()
    if f is None:
        logger.warning("A sealed secure-link token was read but SECURE_LINK_ENC_KEY is unavailable; "
                       "the link cannot be recovered until the correct key is restored.")
        return None
    try:
        return f.decrypt(stored[len(_ENC_PREFIX):].encode("ascii")).decode("utf-8")
    except (InvalidToken, ValueError, TypeError):
        logger.warning("A sealed secure-link token failed authenticated decryption "
                       "(wrong key or tampered ciphertext); recovery refused.")
        return None
