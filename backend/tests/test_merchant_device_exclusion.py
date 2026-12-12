"""Merchant Device Exclusion — regression tests against the DEMO/UAT lineage (uat/secure-on-demo).

A from-scratch port of the feature's test matrix onto this lineage's actual Secure Payment Links
implementation. There is no merchant-initiated `/create` — a link is minted when an Admin assigns
a receiving account to an ordinary UPI/IMPS/NEFT/RTGS/BANK deposit (see
app/services/secure_payments.py's `deliver`, reached via `/api/transactions/{id}/account-submit`).

This lineage additionally supports PER-SESSION JWT revocation (app/core/revocation.py — a plain
/logout revokes just that token's `jti`, distinct from /logout-all's `token_version` bump), which
release/secure-payments-prod-v2 does not have. `_merchant_or_admin_bearer` is written to check it,
so a bearer token a normal /logout already revoked is never treated as "this merchant is still
logged in on this device" (see test_revoked_bearer_token_is_not_treated_as_live below) — belt and
braces only, since the long-lived registration cookie is the mechanism this feature actually
relies on to survive logout.

Covers (mapped from the original spec's test matrix A-L):

* A/E/F - a registered merchant/admin device is blocked on validate, activate, release_details and
  submit_proof, with zero change to opening_count or device_hash on the refused attempt.
* B - a merchant/admin's own still-valid bearer token blocks even with no registration cookie at
  all (e.g. the cookie jar was cleared but localStorage/the token was not) - and conversely the
  registration cookie alone still blocks once that same session has logged out. A token this
  lineage's own /logout has revoked by jti is never treated as "live" either.
* C/D - an unregistered player device is never blocked, and the ordinary player flow (activate ->
  release_details -> submit_proof) is unaffected by the exclusion check.
* G - repeated blocked attempts never consume an opening; a genuine player afterwards still gets
  opening #1.
* H - a blocked device gets the IDENTICAL (status, code, message) a nonexistent token gets.
* I - a forged, empty or missing marker never blocks.
* Fail-closed - any error while classifying the device blocks the request.
* Registration (app/core/merchant_device.py) - a new marker is minted once per browser profile,
  the marker is never rotated on repeat login, only its SHA-256 hash is ever stored, and different
  browsers get different markers.
* The auth-side immediate registration (app/api/routes/auth.py's `_register_merchant_device`,
  wired into verify-otp/logout-all) sets the correctly-scoped cookie once and reuses it afterwards,
  and is a true no-op when SECURE_LINKS_ENABLED is False.
* The "existing session" fallback in app.core.deps.get_current_user registers a device on an
  already-authenticated session's very next ordinary request - no new login required - restricted
  to Merchant/Admin/Super Admin, and is a safe no-op for the one manual (non-DI) call site that
  supplies neither `request` nor `response` (transactions.py's `_guard_secure_rows`).
"""
from __future__ import annotations

from datetime import date, datetime, timedelta

import pytest
import pytest_asyncio
from cryptography.fernet import Fernet
from fastapi import Depends, FastAPI, Response
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.api.routes import transactions as txr
from app.api.routes.auth import _register_merchant_device
from app.core import config
from app.core import merchant_device as mdev
from app.core import revocation
from app.core.deps import get_current_user, get_db
from app.core.security import create_access_token, new_token_id, TOKEN_ID_CLAIM
from app.db.session import Base
from app.models.models import (
    AccountMaster, AccountType, AdminUpi, MerchantDevice, SecurePaymentSession, User, UserRole,
)
from app.schemas.schemas import AccountSubmitRequest, DepositCreate
from app.services import secure_payments as securepay

from test_secure_payments import PNG as PROOF  # a genuine, decodable image


# -- fixtures (mirrors test_secure_payments.py's conventions in this same lineage) --------------

@pytest_asyncio.fixture
async def db():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    Session = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with Session() as session:
        yield session
    await engine.dispose()


@pytest.fixture(autouse=True)
def safe_refs_and_no_cache(monkeypatch):
    counter = {"n": 0}

    async def fake_next_ref(db, kind, code=None):
        counter["n"] += 1
        return str(counter["n"])

    async def fake_cache(*a, **kw):
        return None

    monkeypatch.setattr(txr, "_next_ref", fake_next_ref)
    monkeypatch.setattr(txr, "cache_delete", fake_cache)
    return counter


@pytest.fixture
def links_enabled(monkeypatch):
    monkeypatch.setattr(config.settings, "SECURE_LINKS_ENABLED", True)
    monkeypatch.setattr(config.settings, "SECURE_LINK_ENC_KEY", Fernet.generate_key().decode())
    monkeypatch.setattr(config.settings, "SECURE_LINK_BASE_URL", "https://pay.example.com")
    monkeypatch.setattr(config.settings, "MERCHANT_DEVICE_COOKIE_DOMAIN", ".win365jackpot.com")
    monkeypatch.setattr(config.settings, "MERCHANT_DEVICE_COOKIE_DAYS", 365)
    monkeypatch.setattr(config.settings, "SECURE_COOKIE_SECURE", True)
    return config.settings


@pytest.fixture
def links_disabled(monkeypatch):
    monkeypatch.setattr(config.settings, "SECURE_LINKS_ENABLED", False)
    return config.settings


def _admin(uid: int = 1, name: str = "Priya Nair") -> User:
    return User(id=uid, username="admin1", name=name, role=UserRole.ADMIN)


async def _merchant(db: AsyncSession, uid: int = 7) -> User:
    user = User(id=uid, username=f"op{uid}", name="BELLAGIO", role=UserRole.MERCHANT,
               hashed_password="x", email=f"op{uid}@test.local", merchant_role="DATA_OPERATOR",
               pay_in="DEP")
    db.add(user)
    await db.flush()
    return user


async def _persisted_admin(db: AsyncSession, uid: int = 99, name: str = "Priya Nair") -> User:
    user = User(id=uid, username=f"admin{uid}", name=name, role=UserRole.ADMIN,
               hashed_password="x", email=f"admin{uid}@test.local")
    db.add(user)
    await db.flush()
    return user


async def _account(db: AsyncSession, ref: str = "ACC1") -> AccountMaster:
    acc = AccountMaster(
        reference_number=ref, account_name="sindu", account_number=f"AC{ref}",
        ifsc_code="HDFC0001234", bank_name="HDFC Bank", branch="Mumbai",
        account_type=AccountType.CURRENT, status="ACTIVE", created_date=date.today(),
        created_time="10:00:00", highest_credit=900000.0, highest_debit=50000.0,
        bank_daily_credit_limit=900000.0, bank_daily_debit_limit=900000.0,
        cdm_daily_limit=100000.0,
    )
    db.add(acc)
    # A UPI deposit needs a usable UPI ID on the receiving account, or no link is generated.
    db.add(AdminUpi(label=f"recv-{ref}", upi_id=f"{ref.lower()}.recv@hdfcbank", account_ref=ref, status="ACTIVE"))
    await db.flush()
    return acc


def _upi_payload(amount: float = 10000.0, member: str = "MBR1") -> DepositCreate:
    return DepositCreate(amount=amount, depositType="UPI", memberName="Test Member", memberId=member)


async def _assign(db, tx_id: str, ref: str = "ACC1", actor: User | None = None) -> dict:
    # UPI (and every other allocatable) deposit type here is Account-Details-Image-only: no bank
    # details text may be sent alongside the account reference (see account_details_image.py).
    return await txr.account_submit(
        tx_id, AccountSubmitRequest(adminRef=ref), db, actor or _admin())


def _raw_token_from(link: str) -> str:
    return link.split("#", 1)[1]


async def _live_link(db) -> tuple[str, User]:
    """A merchant deposit with an account assigned -> an ACTIVE session + its raw token."""
    merchant = await _merchant(db)
    await _account(db)
    out = await txr.create_deposit(_upi_payload(), db, merchant)
    sent = await _assign(db, out["id"])
    return _raw_token_from(sent["secureLink"]), merchant


async def _register_device(db, user_id: int) -> str:
    """Directly register a merchant/admin device; returns the RAW marker (what a cookie holds)."""
    result = await mdev.register(db, existing_marker=None, user_id=user_id)
    assert result.issued_marker
    return result.issued_marker


def _bearer(user: User) -> str:
    return f"Bearer {create_access_token({'sub': str(user.id), 'ver': int(user.token_version or 0)})}"


# === A/E/F - blocked on every player-facing function, before any state changes =================

@pytest.mark.asyncio
async def test_registered_merchant_device_blocked_on_validate_and_activate(db, links_enabled):
    raw_token, merchant = await _live_link(db)
    marker = await _register_device(db, merchant.id)

    with pytest.raises(securepay.SecureLinkError) as e1:
        await securepay.validate(db, raw_token, merchant_marker=marker)
    assert e1.value.status_code == 404

    with pytest.raises(securepay.SecureLinkError) as e2:
        await securepay.activate(
            db, raw_token=raw_token, device_cookie=None, ip="1.2.3.4", user_agent="pytest",
            merchant_marker=marker)
    assert e2.value.status_code == 404

    session = (await db.execute(select(SecurePaymentSession))).scalars().first()
    assert session.opening_count == 0
    assert session.device_hash is None


@pytest.mark.asyncio
async def test_blocked_on_release_details_even_with_the_players_own_device_cookie(db, links_enabled):
    raw_token, merchant = await _live_link(db)
    activation = await securepay.activate(
        db, raw_token=raw_token, device_cookie=None, ip="1.2.3.4", user_agent="pytest")
    marker = await _register_device(db, merchant.id)

    with pytest.raises(securepay.SecureLinkError) as e:
        await securepay.release_details(
            db, raw_token=raw_token, device_cookie=activation.device_secret, merchant_marker=marker)
    assert e.value.status_code == 404


@pytest.mark.asyncio
async def test_blocked_on_submit_proof_leaves_session_state_untouched(db, links_enabled):
    raw_token, merchant = await _live_link(db)
    activation = await securepay.activate(
        db, raw_token=raw_token, device_cookie=None, ip="1.2.3.4", user_agent="pytest")
    marker = await _register_device(db, merchant.id)

    with pytest.raises(securepay.SecureLinkError):
        await securepay.submit_proof(
            db, raw_token=raw_token, device_cookie=activation.device_secret,
            csrf_header=activation.csrf_token, utr="UTR1234567", proof_values=[PROOF],
            merchant_marker=marker)

    session = (await db.execute(select(SecurePaymentSession))).scalars().first()
    assert session.status == securepay.ACTIVE, "a refused proof submission must not change state"


# === B - the live bearer token blocks on its own; the marker alone blocks after logout =========

@pytest.mark.asyncio
async def test_live_merchant_bearer_blocks_even_without_any_registration_cookie(db, links_enabled):
    raw_token, merchant = await _live_link(db)

    with pytest.raises(securepay.SecureLinkError) as e:
        await securepay.activate(
            db, raw_token=raw_token, device_cookie=None, ip="1.2.3.4", user_agent="pytest",
            auth_header=_bearer(merchant))
    assert e.value.status_code == 404


@pytest.mark.asyncio
async def test_live_admin_bearer_also_blocks(db, links_enabled):
    raw_token, _ = await _live_link(db)
    admin = await _persisted_admin(db)

    with pytest.raises(securepay.SecureLinkError):
        await securepay.validate(db, raw_token, auth_header=_bearer(admin))


@pytest.mark.asyncio
async def test_registration_marker_alone_still_blocks_after_logout(db, links_enabled):
    """Simulates the exact scenario the feature exists for: the merchant has logged out (no bearer
    token to present any more), but their browser's registration marker survives logout, so the
    device is still refused."""
    raw_token, merchant = await _live_link(db)
    marker = await _register_device(db, merchant.id)

    with pytest.raises(securepay.SecureLinkError):
        await securepay.activate(
            db, raw_token=raw_token, device_cookie=None, ip="1.2.3.4", user_agent="pytest",
            merchant_marker=marker, auth_header=None)


@pytest.mark.asyncio
async def test_revoked_bearer_token_is_not_treated_as_live(db, links_enabled):
    """This lineage's own /logout revokes a session token by its `jti` (app/core/revocation.py) —
    distinct from prod-v2, which has no per-session revocation. A token that /logout already
    revoked must not count as "the merchant is still logged in on this device": with no
    registration cookie either, the player flow proceeds normally."""
    raw_token, merchant = await _live_link(db)
    jti = new_token_id()
    token = create_access_token(
        {"sub": str(merchant.id), "ver": int(merchant.token_version or 0), TOKEN_ID_CLAIM: jti})
    await revocation.revoke_token(
        db, jti=jti, user_id=merchant.id, expires_at=datetime.utcnow() + timedelta(hours=1))

    preview = await securepay.validate(db, raw_token, auth_header=f"Bearer {token}")
    assert preview["status"] == securepay.ACTIVE


# === C/D - an unregistered player device is never affected =====================================

@pytest.mark.asyncio
async def test_full_player_happy_path_is_unaffected_by_the_exclusion_check(db, links_enabled):
    raw_token, _ = await _live_link(db)

    preview = await securepay.validate(db, raw_token)
    assert preview["status"] == securepay.ACTIVE

    activation = await securepay.activate(
        db, raw_token=raw_token, device_cookie=None, ip="1.2.3.4", user_agent="pytest")
    assert activation.opening_number == 1

    details = await securepay.release_details(
        db, raw_token=raw_token, device_cookie=activation.device_secret,
        ip="1.2.3.4", user_agent="pytest")
    # The fixture deposit is UPI: its player view carries no bank-account fields at all.
    assert details["paymentMethod"] == "UPI" and "accountNumber" not in details

    result = await securepay.submit_proof(
        db, raw_token=raw_token, device_cookie=activation.device_secret,
        csrf_header=activation.csrf_token, utr="UTR1234567", proof_values=[PROOF],
        ip="1.2.3.4", user_agent="pytest")
    assert result["status"] == securepay.PROOF_SUBMITTED


# === G - repeated blocked attempts never consume an opening =====================================

@pytest.mark.asyncio
async def test_repeated_blocked_attempts_never_consume_an_opening(db, links_enabled):
    raw_token, merchant = await _live_link(db)
    marker = await _register_device(db, merchant.id)

    for _ in range(5):
        with pytest.raises(securepay.SecureLinkError):
            await securepay.activate(
                db, raw_token=raw_token, device_cookie=None, ip="1.2.3.4", user_agent="pytest",
                merchant_marker=marker)

    session = (await db.execute(select(SecurePaymentSession))).scalars().first()
    assert session.opening_count == 0
    assert session.device_hash is None

    activation = await securepay.activate(
        db, raw_token=raw_token, device_cookie=None, ip="9.9.9.9", user_agent="pytest")
    assert activation.opening_number == 1, "a genuine player must still get opening #1 afterwards"


# === H - anti-enumeration: identical error for a blocked-valid vs a nonexistent token ==========

@pytest.mark.asyncio
async def test_blocked_device_gets_the_same_error_as_a_nonexistent_token(db, links_enabled):
    raw_token, merchant = await _live_link(db)
    marker = await _register_device(db, merchant.id)

    with pytest.raises(securepay.SecureLinkError) as blocked:
        await securepay.activate(
            db, raw_token=raw_token, device_cookie=None, ip=None, user_agent=None,
            merchant_marker=marker)
    with pytest.raises(securepay.SecureLinkError) as bogus:
        await securepay.activate(
            db, raw_token="totally-made-up-token", device_cookie=None, ip=None, user_agent=None)

    assert (blocked.value.status_code, blocked.value.code, blocked.value.message) == \
           (bogus.value.status_code, bogus.value.code, bogus.value.message)


# === I - a forged, empty or missing marker never blocks =========================================

@pytest.mark.asyncio
async def test_missing_marker_does_not_block(db, links_enabled):
    raw_token, _ = await _live_link(db)
    assert (await securepay.validate(db, raw_token, merchant_marker=None))["status"] == securepay.ACTIVE


@pytest.mark.asyncio
async def test_empty_marker_does_not_block(db, links_enabled):
    raw_token, _ = await _live_link(db)
    assert (await securepay.validate(db, raw_token, merchant_marker=""))["status"] == securepay.ACTIVE


@pytest.mark.asyncio
async def test_forged_marker_does_not_block(db, links_enabled):
    raw_token, _ = await _live_link(db)
    out = await securepay.validate(db, raw_token, merchant_marker="sha256-cannot-be-guessed")
    assert out["status"] == securepay.ACTIVE


# === Fail-closed ==================================================================================

@pytest.mark.asyncio
async def test_fails_closed_when_device_classification_raises(db, links_enabled, monkeypatch):
    raw_token, _ = await _live_link(db)

    async def boom(*_a, **_kw):
        raise RuntimeError("boom")

    monkeypatch.setattr(mdev, "is_registered", boom)

    with pytest.raises(securepay.SecureLinkError) as e:
        await securepay.validate(db, raw_token, merchant_marker="whatever")
    assert e.value.status_code == 404


# === Registration (app/core/merchant_device.py) - pure crypto/DB logic =========================

@pytest.mark.asyncio
async def test_register_mints_a_marker_and_stores_only_its_sha256_hash(db):
    result = await mdev.register(db, existing_marker=None, user_id=1)
    assert result.issued_marker

    rows = (await db.execute(select(MerchantDevice))).scalars().all()
    assert len(rows) == 1
    assert rows[0].device_hash == mdev.hash_marker(result.issued_marker)
    assert len(rows[0].device_hash) == 64 and rows[0].device_hash != result.issued_marker


@pytest.mark.asyncio
async def test_register_reuses_the_same_row_and_never_rotates_the_marker(db):
    first = await mdev.register(db, existing_marker=None, user_id=1)

    second = await mdev.register(db, existing_marker=first.issued_marker, user_id=2)

    assert second.issued_marker is None, "an existing browser profile must not get a new cookie"
    rows = (await db.execute(select(MerchantDevice))).scalars().all()
    assert len(rows) == 1
    assert rows[0].user_id == 2, "the row follows whoever most recently logged in on this browser"


@pytest.mark.asyncio
async def test_different_browsers_get_different_markers(db):
    a = await mdev.register(db, existing_marker=None, user_id=1)
    b = await mdev.register(db, existing_marker=None, user_id=1)

    assert a.issued_marker != b.issued_marker
    rows = (await db.execute(select(MerchantDevice))).scalars().all()
    assert len(rows) == 2


@pytest.mark.asyncio
async def test_is_registered_true_only_for_a_genuinely_known_marker(db):
    result = await mdev.register(db, existing_marker=None, user_id=1)

    assert await mdev.is_registered(db, result.issued_marker) is True
    assert await mdev.is_registered(db, "forged-marker") is False
    assert await mdev.is_registered(db, None) is False
    assert await mdev.is_registered(db, "") is False


# === Immediate (login-time) registration - app/api/routes/auth.py ==============================

class _FakeRequest:
    def __init__(self, cookies: dict | None = None):
        self.cookies = cookies or {}


def _set_cookie_header(response: Response) -> str | None:
    for name, value in response.raw_headers:
        if name.lower() == b"set-cookie":
            return value.decode()
    return None


@pytest.mark.asyncio
async def test_register_merchant_device_sets_a_correctly_scoped_cookie(db, links_enabled):
    merchant = await _merchant(db)
    response = Response()

    await _register_merchant_device(db, _FakeRequest(), response, merchant)

    cookie = _set_cookie_header(response)
    assert cookie is not None and cookie.startswith("md_reg=")
    assert "HttpOnly" in cookie
    assert "Secure" in cookie
    assert "samesite=strict" in cookie.lower()
    assert "Domain=.win365jackpot.com" in cookie
    assert "Max-Age=31536000" in cookie
    assert "Path=/" in cookie

    rows = (await db.execute(select(MerchantDevice))).scalars().all()
    assert len(rows) == 1 and rows[0].user_id == merchant.id


@pytest.mark.asyncio
async def test_register_merchant_device_reuses_an_existing_cookie_without_reissuing(db, links_enabled):
    merchant = await _merchant(db)
    first = Response()
    await _register_merchant_device(db, _FakeRequest(), first, merchant)
    marker = _set_cookie_header(first).split("md_reg=", 1)[1].split(";", 1)[0]

    second = Response()
    await _register_merchant_device(db, _FakeRequest({"md_reg": marker}), second, merchant)

    assert _set_cookie_header(second) is None
    rows = (await db.execute(select(MerchantDevice))).scalars().all()
    assert len(rows) == 1, "a repeat login from the same browser must not mint a second row"


@pytest.mark.asyncio
async def test_register_merchant_device_is_a_noop_when_the_feature_is_disabled(db, links_disabled):
    merchant = await _merchant(db)
    response = Response()

    await _register_merchant_device(db, _FakeRequest(), response, merchant)

    assert _set_cookie_header(response) is None
    assert (await db.execute(select(MerchantDevice))).scalars().all() == []


# === Existing-session fallback - app/core/deps.get_current_user ================================

def _fake_db_returning(user: User):
    class _Result:
        def scalar_one_or_none(self):
            return user

        def first(self):
            return None

    class _DB:
        def __init__(self):
            self.added = []

        async def execute(self, *_a, **_kw):
            return _Result()

        def add(self, obj):
            self.added.append(obj)

        async def flush(self):
            pass

    return _DB()


def _app_with_protected_route(db):
    app = FastAPI()

    @app.get("/protected")
    async def protected(u: User = Depends(get_current_user)):
        return {"id": u.id}

    async def _get_db():
        yield db

    app.dependency_overrides[get_db] = _get_db
    return app


@pytest.mark.asyncio
async def test_existing_merchant_session_is_registered_on_its_next_ordinary_request(links_enabled):
    merchant = User(id=7, username="op7", role=UserRole.MERCHANT, active=True, token_version=0)
    db = _fake_db_returning(merchant)
    app = _app_with_protected_route(db)
    token = create_access_token({"sub": "7", "ver": 0})

    client = TestClient(app)
    r1 = client.get("/protected", headers={"Authorization": f"Bearer {token}"})
    assert r1.status_code == 200
    set_cookie = r1.headers.get("set-cookie", "")
    assert "md_reg=" in set_cookie
    assert len(db.added) == 1, "no login happened - this must be the lazy, existing-session path"

    # The real cookie is scoped to Domain=.win365jackpot.com, which httpx's cookie jar will not
    # attach back to the "testserver" host this TestClient talks to - so the SAME browser's next
    # request is simulated explicitly rather than relying on jar auto-resend.
    marker = set_cookie.split("md_reg=", 1)[1].split(";", 1)[0]
    client.cookies.set("md_reg", marker)
    r2 = client.get("/protected", headers={"Authorization": f"Bearer {token}"})
    assert "set-cookie" not in r2.headers
    assert len(db.added) == 1


@pytest.mark.asyncio
async def test_existing_session_fallback_respects_the_feature_flag(links_disabled):
    merchant = User(id=7, username="op7", role=UserRole.MERCHANT, active=True, token_version=0)
    db = _fake_db_returning(merchant)
    app = _app_with_protected_route(db)
    token = create_access_token({"sub": "7", "ver": 0})

    r = TestClient(app).get("/protected", headers={"Authorization": f"Bearer {token}"})

    assert r.status_code == 200
    assert "set-cookie" not in r.headers
    assert db.added == []


@pytest.mark.asyncio
async def test_existing_session_fallback_skips_support_agents(links_enabled):
    agent = User(id=9, username="sup9", role=UserRole.SUPPORT_AGENT, active=True, token_version=0)
    db = _fake_db_returning(agent)
    app = _app_with_protected_route(db)
    token = create_access_token({"sub": "9", "ver": 0})

    r = TestClient(app).get("/protected", headers={"Authorization": f"Bearer {token}"})

    assert r.status_code == 200
    assert "set-cookie" not in r.headers
    assert db.added == []


@pytest.mark.asyncio
async def test_direct_call_without_request_or_response_is_safe(links_enabled):
    """Pins the one manual, non-DI call site (transactions.py's `_guard_secure_rows`, which calls
    `get_current_user(token=..., db=db)` directly and supplies neither `request` nor `response`):
    it must keep returning the user normally, never raise, and simply skip registration."""
    merchant = User(id=7, username="op7", role=UserRole.MERCHANT, active=True, token_version=0)
    db = _fake_db_returning(merchant)
    token = create_access_token({"sub": "7", "ver": 0})

    user = await get_current_user(token=token, db=db)

    assert user is merchant
    assert db.added == []
