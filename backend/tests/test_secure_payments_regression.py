"""Additive regression tests for the Secure Payment Links audit (test-only).

The audit found two requirements that were implemented on the canonical UAT build but not pinned
by a dedicated test:

  * the unauthenticated PLAYER endpoints enforce the real fixed-window rate limit (HTTP 429 once
    the configured cap is passed), and
  * the recoverable link token is exactly 32 cryptographically-random bytes (256 bits).

Both exercise the REAL production code paths. The limiter runs its real algorithm and its real
per-endpoint limits against an in-memory counter standing in for Redis — exactly as
``tests/test_rate_limit.py`` does — so rate limiting is tested, never disabled or weakened. These
tests build their own app and do not touch the shared ``env`` fixture, so the existing functional
suite (which runs with the limiter stubbed to always-allow) is unaffected. Token VALUES are never
logged or asserted against — only the configured byte count, the requested size and the decoded
length.
"""
from __future__ import annotations

import base64
from types import SimpleNamespace
import re

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.routes import secure_payments as sp_routes
from app.core import ratelimit
from app.core import secure_links as sl
from app.core.config import settings
from app.db.session import get_db


# ══════════════════════════════ TEST 1 — player-endpoint rate limiting ══════════════════════════════
class _CountingRedis:
    """In-memory fixed-window counter exposing only the three ops ``ratelimit._allow`` uses
    (``incr``/``expire``/``ttl``). Stands in for Redis so the real limiter algorithm and the real
    per-endpoint limits are exercised without a network dependency."""

    def __init__(self) -> None:
        self.counts: dict[str, int] = {}

    async def incr(self, key: str) -> int:
        self.counts[key] = self.counts.get(key, 0) + 1
        return self.counts[key]

    async def expire(self, key: str, ttl: int) -> bool:
        return True

    async def ttl(self, key: str) -> int:
        return 30


class _NoRowsResult:
    """A SELECT result where every lookup misses, so each under-limit request resolves to a clean
    404 ("invalid link") without a database — the rate-limit dependency is what we are proving."""

    def first(self):
        return None

    def scalar_one_or_none(self):
        return None

    def scalars(self):
        return self

    def all(self):
        return []


class _FakeDB:
    """Just enough of the AsyncSession surface the player handlers touch before they reject an
    unknown token. No data is ever returned, so no real database is needed."""

    async def execute(self, *args, **kwargs):
        return _NoRowsResult()

    async def commit(self):
        return None

    async def rollback(self):
        return None

    def add(self, *args, **kwargs):
        return None

    async def flush(self):
        return None


async def _fake_get_db():
    yield _FakeDB()


# The configured fixed-window limits on the four unauthenticated player endpoints
# (see app/api/routes/secure_payments.py). Bodies use an unknown token so each allowed request
# resolves to 404 — only the (limit+1)-th, refused by the limiter, is 429.
_PLAYER_ENDPOINTS = [
    ("validate", "/api/secure-payments/validate", {"token": "no-such-token"}, 120),
    ("activate", "/api/secure-payments/activate", {"token": "no-such-token"}, 60),
    ("details", "/api/secure-payments/details", {"token": "no-such-token"}, 60),
    ("submit-proof", "/api/secure-payments/submit-proof",
     {"token": "no-such-token", "utr": "UTR000111222333",
      "proof": "data:image/png;base64," + base64.b64encode(b"x").decode()}, 30),
]


@pytest.mark.parametrize("name, path, body, limit",
                         _PLAYER_ENDPOINTS, ids=[e[0] for e in _PLAYER_ENDPOINTS])
def test_player_endpoint_enforces_rate_limit_429(monkeypatch, name, path, body, limit):
    """Each player endpoint allows exactly its configured number of requests per window from one
    client, then refuses the next with HTTP 429 + a Retry-After header. The real limiter runs
    (fed by an in-memory counter); it is never disabled or weakened."""
    fake = _CountingRedis()

    async def _fake_client():
        return fake

    # Real ratelimit._allow, real limits — only the Redis backend is the in-memory fake.
    monkeypatch.setattr(ratelimit, "_client", _fake_client)
    # Freeze the limiter's clock: its window is a fixed 60 s bucket, so a minute boundary falling
    # in the middle of the burst would reset the counter and make this assertion flaky.
    monkeypatch.setattr(ratelimit, "time", SimpleNamespace(time=lambda: 1_800_000_000.0))
    # The endpoints 404 when the feature is off; turn it on so the limiter is actually reached.
    monkeypatch.setattr(settings, "SECURE_LINKS_ENABLED", True)

    app = FastAPI()
    app.include_router(sp_routes.router)
    app.dependency_overrides[get_db] = _fake_get_db
    client = TestClient(app)

    # Up to the limit: the request reaches the handler (unknown token → 404), never throttled.
    for _ in range(limit):
        assert client.post(path, json=body).status_code != 429, f"{name} throttled early"
    blocked = client.post(path, json=body)
    assert blocked.status_code == 429, f"{name} not throttled past the cap"
    assert int(blocked.headers["Retry-After"]) >= 1


def test_player_rate_limits_are_isolated_per_scope(monkeypatch):
    """Exhausting one player endpoint's budget does not spend another's: each has its own scope
    key, so a saturated /submit-proof leaves /validate fully available."""
    fake = _CountingRedis()

    async def _fake_client():
        return fake

    monkeypatch.setattr(ratelimit, "_client", _fake_client)
    # Freeze the limiter's clock: its window is a fixed 60 s bucket, so a minute boundary falling
    # in the middle of the burst would reset the counter and make this assertion flaky.
    monkeypatch.setattr(ratelimit, "time", SimpleNamespace(time=lambda: 1_800_000_000.0))
    monkeypatch.setattr(settings, "SECURE_LINKS_ENABLED", True)

    app = FastAPI()
    app.include_router(sp_routes.router)
    app.dependency_overrides[get_db] = _fake_get_db
    client = TestClient(app)

    proof_body = {"token": "no-such-token", "utr": "UTR000111222333",
                  "proof": "data:image/png;base64," + base64.b64encode(b"x").decode()}
    # Drive /submit-proof one past its cap of 30 → 429.
    for _ in range(30):
        assert client.post("/api/secure-payments/submit-proof", json=proof_body).status_code != 429
    assert client.post("/api/secure-payments/submit-proof", json=proof_body).status_code == 429
    # /validate shares the same client/IP but a different scope — still allowed.
    assert client.post("/api/secure-payments/validate", json={"token": "no-such-token"}).status_code != 429


# ══════════════════════════════ TEST 2 — link-token entropy ══════════════════════════════
def test_link_token_is_32_random_bytes_with_expected_encoding(monkeypatch):
    """``new_token()`` requests exactly 32 cryptographically-random bytes (256 bits) from
    ``secrets`` and returns them URL-safe-base64 without padding: 43 characters that decode back
    to 32 bytes. Token VALUES are never logged or compared — only the configured byte count, the
    requested size and the decoded length."""
    assert sl._TOKEN_BYTES == 32  # 256 bits, per the security spec

    captured: dict[str, int] = {}
    real_token_urlsafe = sl.secrets.token_urlsafe

    def _spy(nbytes=None):
        captured["nbytes"] = nbytes
        return real_token_urlsafe(nbytes)

    monkeypatch.setattr(sl.secrets, "token_urlsafe", _spy)

    token = sl.new_token()

    assert captured["nbytes"] == 32                       # exactly 32 bytes were requested
    assert isinstance(token, str) and len(token) == 43    # len(secrets.token_urlsafe(32))
    assert re.fullmatch(r"[A-Za-z0-9_-]{43}", token)      # URL-safe base64 alphabet, no padding
    decoded = base64.urlsafe_b64decode(token + "=" * (-len(token) % 4))
    assert len(decoded) == 32                             # decodes to 256 bits of entropy
    assert sl.new_token() != sl.new_token()               # fresh each call
