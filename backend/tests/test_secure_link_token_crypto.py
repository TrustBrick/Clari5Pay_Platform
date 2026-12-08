"""Unit tests for the Secure Payment Link token primitives — hashing (lookup), constant-time
comparison, and the authenticated at-rest encryption of the RECOVERABLE link token.

Policy pinned down here:
  * The SHA-256 ``token_hash`` is the lookup key and is independent of encryption.
  * With a key configured, the stored recoverable token is sealed (prefixed ciphertext, != raw) and
    round-trips back to the raw token for an authorized path.
  * With NO key configured, storage degrades to the prior plaintext behaviour (local/dev/tests) —
    documented, and refused at startup for protected environments that enable the feature.
  * A legacy plaintext row (no prefix) is read back verbatim — no destructive migration.
  * A wrong key, tampered ciphertext, or a missing key on read FAIL SAFE (return None) and NEVER
    regenerate a token.

Run from the backend directory:  python -m pytest tests/test_secure_link_token_crypto.py -v
"""
from __future__ import annotations

from cryptography.fernet import Fernet

from app.core import secure_links as sl
from app.core.config import settings

KEY_A = Fernet.generate_key().decode()
KEY_B = Fernet.generate_key().decode()


def _set_key(monkeypatch, key: str | None):
    monkeypatch.setattr(settings, "SECURE_LINK_ENC_KEY", key or "")
    monkeypatch.setattr(sl, "_fernet_inst", None)


# ── Hash lookup + constant-time compare ──────────────────────────────────────────────────────────
def test_token_and_hash_generation():
    raw = sl.new_token()
    assert isinstance(raw, str) and len(raw) >= 43          # >= 256 bits, urlsafe
    assert sl.new_token() != raw                            # fresh each time
    h = sl.hash_value(raw)
    assert h == sl.hash_value(raw) and len(h) == 64         # deterministic sha256 hex
    assert sl.hash_value(sl.new_token()) != h


def test_constant_time_eq():
    assert sl.constant_time_eq("abc", "abc") is True
    assert sl.constant_time_eq("abc", "abd") is False
    assert sl.constant_time_eq("", "x") is False
    assert sl.constant_time_eq(None, None) is False


# ── Encryption round-trip (key present) ─────────────────────────────────────────────────────────
def test_encrypt_roundtrip_with_key(monkeypatch):
    _set_key(monkeypatch, KEY_A)
    assert sl.encryption_available() is True
    raw = sl.new_token()
    stored = sl.encrypt_token(raw)
    assert stored.startswith("enc:v1:")                     # tagged
    assert raw not in stored                                # raw not recoverable from ciphertext form
    assert sl.decrypt_token(stored) == raw                  # authorized recovery works


def test_two_encryptions_differ_but_both_decrypt(monkeypatch):
    _set_key(monkeypatch, KEY_A)
    raw = sl.new_token()
    a, b = sl.encrypt_token(raw), sl.encrypt_token(raw)
    assert a != b                                           # Fernet nonce/timestamp → distinct ciphertexts
    assert sl.decrypt_token(a) == raw == sl.decrypt_token(b)


# ── No key configured → legacy plaintext behaviour ──────────────────────────────────────────────
def test_no_key_stores_plaintext_and_reads_back(monkeypatch):
    _set_key(monkeypatch, None)
    assert sl.encryption_available() is False
    raw = sl.new_token()
    assert sl.encrypt_token(raw) == raw                     # passthrough (documented dev degradation)
    assert sl.decrypt_token(raw) == raw                     # legacy plaintext read


def test_legacy_plaintext_row_read_even_with_key(monkeypatch):
    _set_key(monkeypatch, KEY_A)
    legacy = sl.new_token()                                 # stored before encryption existed (no prefix)
    assert sl.decrypt_token(legacy) == legacy               # back-compat, no destructive migration


# ── Fail-safe paths ─────────────────────────────────────────────────────────────────────────────
def test_wrong_key_fails_safe(monkeypatch):
    _set_key(monkeypatch, KEY_A)
    stored = sl.encrypt_token(sl.new_token())
    _set_key(monkeypatch, KEY_B)                            # key rotated / wrong
    assert sl.decrypt_token(stored) is None                 # refused, not regenerated


def test_tampered_ciphertext_fails_safe(monkeypatch):
    _set_key(monkeypatch, KEY_A)
    stored = sl.encrypt_token(sl.new_token())
    tampered = stored[:-2] + ("AA" if not stored.endswith("AA") else "BB")
    assert sl.decrypt_token(tampered) is None


def test_missing_key_on_read_fails_safe(monkeypatch):
    _set_key(monkeypatch, KEY_A)
    stored = sl.encrypt_token(sl.new_token())
    _set_key(monkeypatch, None)                             # key removed after sealing
    assert sl.decrypt_token(stored) is None                 # cannot open; never returns a bogus token


def test_malformed_key_disables_encryption(monkeypatch):
    _set_key(monkeypatch, "not-a-valid-fernet-key")
    assert sl.encryption_available() is False
    raw = sl.new_token()
    assert sl.encrypt_token(raw) == raw                     # treated as no-key (passthrough)
    assert sl.decrypt_token("enc:v1:garbage") is None       # prefixed but unopenable → None


def test_empty_inputs(monkeypatch):
    _set_key(monkeypatch, KEY_A)
    assert sl.decrypt_token(None) is None
    assert sl.decrypt_token("") is None
    assert sl.encrypt_token("") == ""
