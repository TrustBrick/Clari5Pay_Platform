"""Secure Payment Links — startup configuration hardening tests.

Pins one property: when the feature is ON in a PROTECTED environment (production / demo) the stack
refuses to start without a usable Fernet encryption key AND an HTTPS base URL, while it stays a
no-op whenever the feature is OFF or the environment is local. The error message must never contain
the key value.

(This is the minimal, feature-scoped validator ported to Production. The demo lineage folds this
into a broader ``validate_security_config`` that also enforces the JWT SECRET_KEY; that JWT
enforcement is deliberately NOT part of this Secure-Payment-Links-only port, so it is not tested
here.)

Run inside the backend container:

    docker exec -w /app -e PYTHONPATH=/app clari5pay_api \
        python -m pytest tests/test_security_config.py -v
"""
from __future__ import annotations

import pytest

from app.core.config import (
    Settings,
    InsecureConfigurationError,
    validate_secure_links_config,
)


def _settings(**overrides) -> Settings:
    """A Settings built from explicit values only (so the host environment/.env can't leak in)."""
    base = dict(ENVIRONMENT="production", SECRET_KEY="x" * 48)
    base.update(overrides)
    return Settings(**base)


# ── Feature OFF is always a no-op ─────────────────────────────────────────────────────────────

@pytest.mark.parametrize("env", ["production", "demo", "development", "local", "test", ""])
def test_noop_while_links_are_off(env):
    # Even an unusable key is ignored while the feature is disabled.
    validate_secure_links_config(
        _settings(ENVIRONMENT=env, SECURE_LINKS_ENABLED=False, SECURE_LINK_ENC_KEY="not-a-key"))


@pytest.mark.parametrize("env", ["development", "local", "test", "", "staging"])
def test_noop_in_non_protected_env_even_when_on(env):
    # A non-protected environment is left usable without a key (local dev / test).
    validate_secure_links_config(
        _settings(ENVIRONMENT=env, SECURE_LINKS_ENABLED=True, SECURE_LINK_ENC_KEY=""))


# ── Protected environments reject an unsafe configuration when the feature is ON ───────────────

@pytest.mark.parametrize("env", ["production", "demo", "PRODUCTION", "Demo"])
@pytest.mark.parametrize("key", ["", "   ", "not-a-fernet-key", "A" * 20])
def test_protected_env_rejects_unusable_link_key(env, key):
    with pytest.raises(InsecureConfigurationError) as ei:
        validate_secure_links_config(
            _settings(ENVIRONMENT=env, SECURE_LINKS_ENABLED=True, SECURE_LINK_ENC_KEY=key,
                      SECURE_LINK_BASE_URL="https://pay.example.com"))
    if key.strip():
        assert key not in str(ei.value), "the error must not echo the key"


@pytest.mark.parametrize("env", ["production", "demo"])
def test_protected_env_requires_base_url(env):
    from cryptography.fernet import Fernet
    with pytest.raises(InsecureConfigurationError):
        validate_secure_links_config(_settings(
            ENVIRONMENT=env, SECURE_LINKS_ENABLED=True,
            SECURE_LINK_ENC_KEY=Fernet.generate_key().decode(),
            SECURE_LINK_BASE_URL=""))


def test_production_requires_https_base_url():
    from cryptography.fernet import Fernet
    with pytest.raises(InsecureConfigurationError):
        validate_secure_links_config(_settings(
            ENVIRONMENT="production", SECURE_LINKS_ENABLED=True,
            SECURE_LINK_ENC_KEY=Fernet.generate_key().decode(),
            SECURE_LINK_BASE_URL="http://pay.example.com"))


@pytest.mark.parametrize("env", ["production", "demo"])
def test_protected_env_accepts_a_valid_configuration(env):
    from cryptography.fernet import Fernet
    validate_secure_links_config(_settings(
        ENVIRONMENT=env, SECURE_LINKS_ENABLED=True,
        SECURE_LINK_ENC_KEY=Fernet.generate_key().decode(),
        SECURE_LINK_BASE_URL="https://pay.example.com"))
