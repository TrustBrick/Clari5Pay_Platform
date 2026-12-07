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


# ── Production CORS allowlist pins the player hostname ──────────────────────────────────────────
#
# The player portal is served same-origin via Caddy, so browser requests normally do not trigger
# CORS; this test is an *integrity* check that the production allowlist in `backend/main.py`
# contains the correct player subdomain, and that it is a subdomain of the win365jackpot.com apex
# (NOT the merchant-admin clari5pay.in domain, which is not a production host). A regression here
# would mean the shipped deployment docs and the running CORS policy have drifted apart.
def test_production_cors_allowlist_pins_pay_win365jackpot_com():
    import main  # noqa: PLC0415  (the FastAPI app module — imported lazily so we build once)
    # CORSMiddleware is added at app build; dig its options out of the ASGI middleware stack.
    cors = next(
        (m for m in main.app.user_middleware if m.cls.__name__ == "CORSMiddleware"),
        None,
    )
    assert cors is not None, "CORSMiddleware is not installed on the FastAPI app"
    origins = (
        cors.kwargs.get("allow_origins")
        if hasattr(cors, "kwargs")
        else cors.options.get("allow_origins")
    )
    assert "https://pay.win365jackpot.com" in origins, (
        "Production CORS allowlist must include https://pay.win365jackpot.com (the Secure "
        "Payment Links player portal). Found: " + ", ".join(sorted(origins))
    )
    # And must NOT include the wrong-domain hostname that earlier drafts of the deployment
    # docs mentioned; clari5pay.in is not a production host.
    assert "https://pay.clari5pay.in" not in origins, (
        "Production CORS allowlist still references pay.clari5pay.in; that is the wrong apex "
        "domain. The player portal lives on win365jackpot.com."
    )
