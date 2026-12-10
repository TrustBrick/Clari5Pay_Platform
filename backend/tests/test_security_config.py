"""Secure Payment Links configuration hardening (SEC).

Pins one property: when SECURE_LINKS_ENABLED is true, validate_secure_links_config refuses to
start on a missing/invalid encryption key or missing/non-HTTPS base URL, and never echoes the
key. When the feature is off, every other field is irrelevant — deploying this code must change
nothing until an operator opts in.

This is deliberately scoped to the secure-links fields only. It does not test SECRET_KEY / JWT
hardening, which this release does not change.

Run inside the backend container:

    docker exec -w /app -e PYTHONPATH=/app clari5pay_api \
        python -m pytest tests/test_security_config.py -v
"""
from __future__ import annotations

import pytest
from cryptography.fernet import Fernet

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


def test_disabled_by_default():
    """Deploying this code with no config changes must start cleanly: the flag defaults false."""
    validate_secure_links_config(_settings())


@pytest.mark.parametrize("env", ["production", "demo", "development", ""])
def test_link_key_is_not_required_while_links_are_off(env):
    validate_secure_links_config(
        _settings(ENVIRONMENT=env, SECURE_LINKS_ENABLED=False, SECURE_LINK_ENC_KEY="not-a-key"))


@pytest.mark.parametrize("key", ["", "   ", "not-a-fernet-key", "A" * 20])
def test_rejects_unusable_link_key_when_links_are_on(key):
    with pytest.raises(InsecureConfigurationError) as ei:
        validate_secure_links_config(
            _settings(SECURE_LINKS_ENABLED=True, SECURE_LINK_ENC_KEY=key,
                      SECURE_LINK_BASE_URL="https://pay.example.com"))
    if key.strip():
        assert key not in str(ei.value), "the error must not echo the key"


def test_rejects_missing_base_url_when_links_are_on():
    with pytest.raises(InsecureConfigurationError):
        validate_secure_links_config(_settings(
            SECURE_LINKS_ENABLED=True, SECURE_LINK_ENC_KEY=Fernet.generate_key().decode(),
            SECURE_LINK_BASE_URL=""))


def test_rejects_non_https_base_url_in_production():
    with pytest.raises(InsecureConfigurationError):
        validate_secure_links_config(_settings(
            ENVIRONMENT="production", SECURE_LINKS_ENABLED=True,
            SECURE_LINK_ENC_KEY=Fernet.generate_key().decode(),
            SECURE_LINK_BASE_URL="http://pay.example.com"))


def test_accepts_a_valid_configuration():
    validate_secure_links_config(_settings(
        SECURE_LINKS_ENABLED=True, SECURE_LINK_ENC_KEY=Fernet.generate_key().decode(),
        SECURE_LINK_BASE_URL="https://pay.example.com"))
