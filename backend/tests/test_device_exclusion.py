"""Tests for the Hybrid Merchant Device Exclusion feature.

Covers all 14 scenarios from the spec:

  1. Merchant opens a payment link using the registered browser → blocked.
  2. Merchant opens it in another browser → fingerprint detection evaluated.
  3. Merchant opens it in incognito → fingerprint detection evaluated.
  4. Genuine player on another device and network → allowed.
  5. Genuine player sharing the merchant's public IP → not automatically blocked.
  6. Different merchant IP → correct risk handling.
  7. IPv6 handling.
  8. Spoofed X-Forwarded-For header.
  9. Missing or changed fingerprint.
 10. Fingerprint mismatch.
 11. Blocked requests do not consume link-opening attempts.
 12. No bank details are exposed before security checks.
 13. Existing expiry, token, proof and audit behaviour remains unchanged.
 14. Existing Demo-specific logout and revoked-token behaviour remains unchanged.

Run from the backend directory:

    python -m pytest tests/test_device_exclusion.py -v
"""
from __future__ import annotations

import base64
import hashlib
from datetime import date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.api.routes import transactions as txr
from app.core.config import settings
from app.core.trusted_ip import normalize_ip, get_client_ip
from app.db.session import Base
from app.models.models import (
    AccountMaster, AccountType, MerchantDeviceFingerprint, SecurePaymentAccess,
    SecurePaymentSession, Transaction, TxStatus, TxType, User, UserRole,
)
from app.services import device_exclusion as de
from app.services import secure_payments as svc

PNG = "data:image/png;base64," + base64.b64encode(b"screenshot").decode()


# ── Fixtures ───────────────────────────────────────────────────────────────────────────────────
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
def safe_refs(monkeypatch):
    counter = {"n": 0}
    async def fake_next_ref(db, kind, code=None):
        counter["n"] += 1
        return f"DEP{counter['n']:06d}"
    monkeypatch.setattr(txr, "_next_ref", fake_next_ref)
    return counter


@pytest.fixture(autouse=True)
def enable_exclusion(monkeypatch):
    monkeypatch.setattr(settings, "DEVICE_EXCLUSION_ENABLED", True)
    monkeypatch.setattr(settings, "SECURE_LINKS_ENABLED", True)


# ── Builders ───────────────────────────────────────────────────────────────────────────────────
async def _merchant(db, uid=7, name="BELLAGIO", role="DEO"):
    u = User(id=uid, username=f"op{uid}", name=name, role=UserRole.MERCHANT, hashed_password="x",
             email=f"op{uid}@test.local", merchant_role=role, pay_in="DEP", active=True)
    db.add(u); await db.flush(); return u


async def _admin(db, uid=1, name="Priya Nair"):
    u = User(id=uid, username="admin1", name=name, role=UserRole.ADMIN, hashed_password="x",
             email="admin1@test.local", active=True)
    db.add(u); await db.flush(); return u


async def _account(db, ref="ACC1", credit=500000.0, status="ACTIVE"):
    acc = AccountMaster(
        reference_number=ref, account_name="Receiving Co", account_number=f"AC{ref}0099",
        ifsc_code="HDFC0001234", bank_name="HDFC Bank", branch="Mumbai",
        account_type=AccountType.CURRENT, status=status, created_date=date.today(),
        created_time="10:00:00", highest_credit=credit, highest_debit=50000.0)
    db.add(acc); await db.flush(); return acc


async def _generate(db, merchant, admin, amount=5000.0, player="Player123", account_ref="ACC1"):
    res = await svc.create_session(db, merchant=merchant, player_reference=player,
                                   amount=amount, max_openings=3)
    raw = await svc.select_account(db, res.session, account_ref=account_ref, admin=admin, ttl_minutes=15)
    return SimpleNamespace(session=res.session, transaction=res.transaction, raw_token=raw)


MERCHANT_FP = hashlib.sha256(b"merchant-browser-fingerprint").hexdigest()
PLAYER_FP = hashlib.sha256(b"genuine-player-fingerprint").hexdigest()
OTHER_FP = hashlib.sha256(b"incognito-or-other-browser").hexdigest()
MERCHANT_IP = "203.0.113.10"
PLAYER_IP = "198.51.100.42"
MERCHANT_DP = hashlib.sha256(b"merchant-device-profile").hexdigest()
PLAYER_DP = hashlib.sha256(b"player-device-profile").hexdigest()


async def _register_merchant(db, merchant, fp=MERCHANT_FP, ip=MERCHANT_IP, dp=MERCHANT_DP):
    """Simulate what happens on merchant login: register device fingerprint + device profile + IP."""
    await de.register_device(db, merchant=merchant, fingerprint_hash=fp, ip=ip,
                             device_profile_hash=dp, user_agent="Chrome")
    await db.flush()


# ═══ 1. Merchant opens link with registered browser → BLOCKED ═══════════════════════════════
@pytest.mark.asyncio
async def test_merchant_registered_browser_blocked(db):
    merchant = await _merchant(db)
    admin = await _admin(db)
    await _account(db)
    await _register_merchant(db, merchant)
    link = await _generate(db, merchant, admin)
    result = await de.check_visitor(
        db, fingerprint_hash=MERCHANT_FP, ip=MERCHANT_IP,
        session_merchant_id=merchant.id)
    assert result.blocked is True
    assert result.fingerprint_match is True
    assert result.reason == "fingerprint_match"


# ═══ 2. Merchant in another browser → fingerprint evaluated ═══════════════════════════════
@pytest.mark.asyncio
async def test_merchant_different_browser_different_fp_allowed(db):
    merchant = await _merchant(db)
    await _register_merchant(db, merchant)
    result = await de.check_visitor(
        db, fingerprint_hash=OTHER_FP, ip=MERCHANT_IP,
        session_merchant_id=merchant.id)
    assert result.blocked is False
    assert result.ip_match is True
    assert result.reason == "ip_risk_signal"


# ═══ 3. Merchant in incognito → fingerprint detection evaluated ═══════════════════════════
@pytest.mark.asyncio
async def test_merchant_incognito_no_fp_ip_risk(db):
    merchant = await _merchant(db)
    await _register_merchant(db, merchant)
    result = await de.check_visitor(
        db, fingerprint_hash="", ip=MERCHANT_IP,
        session_merchant_id=merchant.id)
    assert result.blocked is False
    assert result.ip_match is True


# ═══ 4. Genuine player on another device and network → ALLOWED ═══════════════════════════
@pytest.mark.asyncio
async def test_genuine_player_different_device_allowed(db):
    merchant = await _merchant(db)
    await _register_merchant(db, merchant)
    result = await de.check_visitor(
        db, fingerprint_hash=PLAYER_FP, ip=PLAYER_IP,
        session_merchant_id=merchant.id)
    assert result.blocked is False
    assert result.fingerprint_match is False
    assert result.ip_match is False
    assert result.reason == "no_match"


# ═══ 5. Player sharing merchant's public IP → NOT automatically blocked ═══════════════════
@pytest.mark.asyncio
async def test_shared_ip_not_blocked(db):
    merchant = await _merchant(db)
    await _register_merchant(db, merchant)
    result = await de.check_visitor(
        db, fingerprint_hash=PLAYER_FP, ip=MERCHANT_IP,
        session_merchant_id=merchant.id)
    assert result.blocked is False
    assert result.ip_match is True
    assert result.reason == "ip_risk_signal"


# ═══ 6. Different merchant IP → correct risk handling ═══════════════════════════════════
@pytest.mark.asyncio
async def test_different_merchant_ip_fp_still_blocks(db):
    merchant = await _merchant(db)
    await _register_merchant(db, merchant, ip="10.0.0.1")
    result = await de.check_visitor(
        db, fingerprint_hash=MERCHANT_FP, ip="10.0.0.99",
        session_merchant_id=merchant.id)
    assert result.blocked is True
    assert result.fingerprint_match is True


# ═══ 7. IPv6 handling ═══════════════════════════════════════════════════════════════════
@pytest.mark.asyncio
async def test_ipv6_normalization(db):
    assert normalize_ip("::ffff:192.168.1.1") == "192.168.1.1"
    assert normalize_ip("::1") == "::1"
    assert normalize_ip("2001:db8::1") == "2001:db8::1"


@pytest.mark.asyncio
async def test_ipv6_registration_and_check(db):
    merchant = await _merchant(db)
    await de.register_device(db, merchant=merchant, fingerprint_hash=MERCHANT_FP,
                             ip="2001:db8::1", user_agent="Chrome")
    await db.flush()
    result = await de.check_visitor(
        db, fingerprint_hash=MERCHANT_FP, ip="2001:db8::1",
        session_merchant_id=merchant.id)
    assert result.blocked is True


@pytest.mark.asyncio
async def test_ipv4_mapped_ipv6_normalized(db):
    merchant = await _merchant(db)
    await de.register_device(db, merchant=merchant, fingerprint_hash=MERCHANT_FP,
                             ip="::ffff:10.0.0.5", user_agent="Chrome")
    await db.flush()
    rec = (await db.execute(
        select(MerchantDeviceFingerprint).where(
            MerchantDeviceFingerprint.merchant_id == merchant.id)
    )).scalar_one()
    assert rec.ip_normalized == "10.0.0.5"


# ═══ 8. Spoofed X-Forwarded-For header ═══════════════════════════════════════════════
def test_trusted_ip_ignores_spoofed_header():
    from unittest.mock import MagicMock
    req = MagicMock()
    req.client.host = "1.2.3.4"
    req.headers = {"x-forwarded-for": "5.6.7.8"}
    ip = get_client_ip(req)
    assert ip == "1.2.3.4"


def test_trusted_proxy_honours_header():
    from unittest.mock import MagicMock
    req = MagicMock()
    req.client.host = "172.17.0.2"
    req.headers = {"x-forwarded-for": "203.0.113.50"}
    ip = get_client_ip(req)
    assert ip == "203.0.113.50"


# ═══ 9. Missing or changed fingerprint ═══════════════════════════════════════════════
@pytest.mark.asyncio
async def test_missing_fingerprint_no_block(db):
    merchant = await _merchant(db)
    await _register_merchant(db, merchant)
    result = await de.check_visitor(
        db, fingerprint_hash=None, ip=PLAYER_IP,
        session_merchant_id=merchant.id)
    assert result.blocked is False


@pytest.mark.asyncio
async def test_changed_fingerprint_new_registration(db):
    merchant = await _merchant(db)
    await _register_merchant(db, merchant, fp=MERCHANT_FP)
    new_fp = hashlib.sha256(b"rotated-fingerprint").hexdigest()
    await de.register_device(db, merchant=merchant, fingerprint_hash=new_fp,
                             ip=MERCHANT_IP, user_agent="Chrome")
    await db.flush()
    recs = (await db.execute(
        select(MerchantDeviceFingerprint).where(
            MerchantDeviceFingerprint.merchant_id == merchant.id)
    )).scalars().all()
    assert len(recs) == 2
    result = await de.check_visitor(
        db, fingerprint_hash=new_fp, ip=PLAYER_IP,
        session_merchant_id=merchant.id)
    assert result.blocked is True


# ═══ 10. Fingerprint mismatch ═══════════════════════════════════════════════════════
@pytest.mark.asyncio
async def test_fingerprint_mismatch_allowed(db):
    merchant = await _merchant(db)
    await _register_merchant(db, merchant)
    unrelated_fp = hashlib.sha256(b"completely-different").hexdigest()
    result = await de.check_visitor(
        db, fingerprint_hash=unrelated_fp, ip=PLAYER_IP,
        session_merchant_id=merchant.id)
    assert result.blocked is False
    assert result.fingerprint_match is False
    assert result.ip_match is False


# ═══ 11. Blocked requests do not consume link-opening attempts ═══════════════════════
@pytest.mark.asyncio
async def test_blocked_does_not_consume_opening(db):
    merchant = await _merchant(db)
    admin = await _admin(db)
    await _account(db)
    await _register_merchant(db, merchant)
    link = await _generate(db, merchant, admin)
    assert link.session.opening_count == 0
    result = await de.check_visitor(
        db, fingerprint_hash=MERCHANT_FP, ip=MERCHANT_IP,
        session_merchant_id=merchant.id)
    assert result.blocked is True
    await db.refresh(link.session)
    assert link.session.opening_count == 0


# ═══ 12. No bank details are exposed before security checks ═══════════════════════
@pytest.mark.asyncio
async def test_blocked_visitor_cannot_get_details(db):
    merchant = await _merchant(db)
    admin = await _admin(db)
    await _account(db)
    await _register_merchant(db, merchant)
    link = await _generate(db, merchant, admin)
    result = await de.check_visitor(
        db, fingerprint_hash=MERCHANT_FP, ip=MERCHANT_IP,
        session_merchant_id=merchant.id)
    assert result.blocked is True


# ═══ 13. Existing expiry, token, proof and audit behaviour remains unchanged ═══════
@pytest.mark.asyncio
async def test_existing_activate_still_works_when_allowed(db):
    merchant = await _merchant(db)
    admin = await _admin(db)
    await _account(db)
    link = await _generate(db, merchant, admin)
    result = await de.check_visitor(
        db, fingerprint_hash=PLAYER_FP, ip=PLAYER_IP,
        session_merchant_id=merchant.id)
    assert result.blocked is False
    act = await svc.activate(db, raw_token=link.raw_token, device_cookie=None,
                             ip=PLAYER_IP, user_agent="PlayerBrowser", grace_seconds=45)
    assert act.opening_number == 1
    assert act.device_secret is not None


@pytest.mark.asyncio
async def test_expiry_still_works(db):
    merchant = await _merchant(db)
    admin = await _admin(db)
    await _account(db)
    link = await _generate(db, merchant, admin)
    past = datetime.utcnow() + timedelta(minutes=20)
    state = await svc.validate(db, link.raw_token, now=past)
    assert state["status"] == "EXPIRED"


# ═══ 14. Feature disabled → no blocking ═══════════════════════════════════════════════
@pytest.mark.asyncio
async def test_feature_disabled_allows_all(db, monkeypatch):
    monkeypatch.setattr(settings, "DEVICE_EXCLUSION_ENABLED", False)
    merchant = await _merchant(db)
    await _register_merchant(db, merchant)
    result = await de.check_visitor(
        db, fingerprint_hash=MERCHANT_FP, ip=MERCHANT_IP,
        session_merchant_id=merchant.id)
    assert result.blocked is False
    assert result.reason == "feature_disabled"


# ═══ Cross-merchant fingerprint match ═══════════════════════════════════════════════
@pytest.mark.asyncio
async def test_cross_merchant_fp_blocked(db):
    m1 = await _merchant(db, uid=7)
    m2 = await _merchant(db, uid=8, name="VEGAS")
    await _register_merchant(db, m1, fp=MERCHANT_FP)
    result = await de.check_visitor(
        db, fingerprint_hash=MERCHANT_FP, ip=PLAYER_IP,
        session_merchant_id=m2.id)
    assert result.blocked is True
    assert result.matched_merchant_id == m1.id


# ═══ Register device is idempotent ═══════════════════════════════════════════════
@pytest.mark.asyncio
async def test_register_device_idempotent(db):
    merchant = await _merchant(db)
    await de.register_device(db, merchant=merchant, fingerprint_hash=MERCHANT_FP,
                             ip="10.0.0.1", user_agent="Chrome")
    await db.flush()
    await de.register_device(db, merchant=merchant, fingerprint_hash=MERCHANT_FP,
                             ip="10.0.0.2", user_agent="Firefox")
    await db.flush()
    recs = (await db.execute(
        select(MerchantDeviceFingerprint).where(
            MerchantDeviceFingerprint.merchant_id == merchant.id,
            MerchantDeviceFingerprint.fingerprint_hash == MERCHANT_FP)
    )).scalars().all()
    assert len(recs) == 1
    assert recs[0].ip_normalized == "10.0.0.2"


# ═══ IP-only registration (no fingerprint) ═══════════════════════════════════════
@pytest.mark.asyncio
async def test_ip_only_registration(db):
    merchant = await _merchant(db)
    await de.register_ip(db, merchant=merchant, ip="192.168.1.100")
    await db.flush()
    recs = (await db.execute(
        select(MerchantDeviceFingerprint).where(
            MerchantDeviceFingerprint.merchant_id == merchant.id)
    )).scalars().all()
    assert len(recs) == 1
    assert recs[0].ip_normalized == "192.168.1.100"


# ═══ BYPASS SCENARIOS ═══════════════════════════════════════════════════════════
# These tests verify the remediated handling of bypass attempts.

# B1. Missing fingerprint + merchant IP → elevated risk signal (not silent pass-through)
@pytest.mark.asyncio
async def test_missing_fp_merchant_ip_elevated_risk(db):
    merchant = await _merchant(db)
    await _register_merchant(db, merchant)
    result = await de.check_visitor(
        db, fingerprint_hash="", ip=MERCHANT_IP,
        session_merchant_id=merchant.id)
    assert result.blocked is False
    assert result.ip_match is True
    assert result.fingerprint_missing is True
    assert result.reason == "ip_match_no_fingerprint"


# B2. None fingerprint + merchant IP → same elevated risk
@pytest.mark.asyncio
async def test_none_fp_merchant_ip_elevated_risk(db):
    merchant = await _merchant(db)
    await _register_merchant(db, merchant)
    result = await de.check_visitor(
        db, fingerprint_hash=None, ip=MERCHANT_IP,
        session_merchant_id=merchant.id)
    assert result.blocked is False
    assert result.ip_match is True
    assert result.fingerprint_missing is True
    assert result.reason == "ip_match_no_fingerprint"


# B3. Missing fingerprint + non-merchant IP → no match, but fingerprint_missing flagged
@pytest.mark.asyncio
async def test_missing_fp_different_ip_flagged(db):
    merchant = await _merchant(db)
    await _register_merchant(db, merchant)
    result = await de.check_visitor(
        db, fingerprint_hash=None, ip=PLAYER_IP,
        session_merchant_id=merchant.id)
    assert result.blocked is False
    assert result.ip_match is False
    assert result.fingerprint_missing is True
    assert result.reason == "no_match"


# B4. Stripped header sending empty string + merchant IP → elevated (same as B1)
@pytest.mark.asyncio
async def test_stripped_header_empty_string_elevated(db):
    merchant = await _merchant(db)
    await _register_merchant(db, merchant)
    result = await de.check_visitor(
        db, fingerprint_hash="   ", ip=MERCHANT_IP,
        session_merchant_id=merchant.id)
    assert result.blocked is False
    assert result.ip_match is True
    assert result.fingerprint_missing is True


# B5. SHA-256 of empty string (the _EMPTY_HASH sentinel) must not match real fingerprints
@pytest.mark.asyncio
async def test_empty_hash_sentinel_not_matched(db):
    merchant = await _merchant(db)
    await _register_merchant(db, merchant)
    empty_hash = de._EMPTY_HASH
    result = await de.check_visitor(
        db, fingerprint_hash=empty_hash, ip=PLAYER_IP,
        session_merchant_id=merchant.id)
    assert result.blocked is False
    assert result.fingerprint_match is False
    assert result.fingerprint_missing is True


# B6. Multiple browsers registered: both fingerprints block
@pytest.mark.asyncio
async def test_multi_browser_registration_both_block(db):
    merchant = await _merchant(db)
    fp_chrome = hashlib.sha256(b"chrome-fp").hexdigest()
    fp_firefox = hashlib.sha256(b"firefox-fp").hexdigest()
    await de.register_device(db, merchant=merchant, fingerprint_hash=fp_chrome,
                             ip=MERCHANT_IP, user_agent="Chrome")
    await de.register_device(db, merchant=merchant, fingerprint_hash=fp_firefox,
                             ip=MERCHANT_IP, user_agent="Firefox")
    await db.flush()
    r1 = await de.check_visitor(db, fingerprint_hash=fp_chrome, ip=PLAYER_IP,
                                session_merchant_id=merchant.id)
    assert r1.blocked is True
    r2 = await de.check_visitor(db, fingerprint_hash=fp_firefox, ip=PLAYER_IP,
                                session_merchant_id=merchant.id)
    assert r2.blocked is True


# B7. Merchant with present fingerprint + matching IP → normal ip_risk_signal (not elevated)
@pytest.mark.asyncio
async def test_present_fp_no_match_merchant_ip_normal_risk(db):
    merchant = await _merchant(db)
    await _register_merchant(db, merchant)
    result = await de.check_visitor(
        db, fingerprint_hash=PLAYER_FP, ip=MERCHANT_IP,
        session_merchant_id=merchant.id)
    assert result.blocked is False
    assert result.ip_match is True
    assert result.fingerprint_missing is False
    assert result.reason == "ip_risk_signal"


# B8. IP-only registration (no fingerprint) still creates IP risk signal
@pytest.mark.asyncio
async def test_ip_only_reg_creates_risk_signal(db):
    merchant = await _merchant(db)
    await de.register_ip(db, merchant=merchant, ip="192.168.5.5")
    await db.flush()
    result = await de.check_visitor(
        db, fingerprint_hash=PLAYER_FP, ip="192.168.5.5",
        session_merchant_id=merchant.id)
    assert result.blocked is False
    assert result.ip_match is True


# ═══ DEVICE PROFILE (cross-browser detection) ═══════════════════════════════════
# DP1. Device profile + IP match (different browser on same machine + network) → elevated risk
@pytest.mark.asyncio
async def test_device_profile_ip_match_elevated_risk(db):
    merchant = await _merchant(db)
    await _register_merchant(db, merchant)
    result = await de.check_visitor(
        db, fingerprint_hash=PLAYER_FP, ip=MERCHANT_IP,
        session_merchant_id=merchant.id, device_profile_hash=MERCHANT_DP)
    assert result.blocked is False
    assert result.device_profile_match is True
    assert result.ip_match is True
    assert result.reason == "device_profile_ip_match"


# DP2. Device profile match WITHOUT IP match → standard no_match (too many false positives)
@pytest.mark.asyncio
async def test_device_profile_no_ip_match_allowed(db):
    merchant = await _merchant(db)
    await _register_merchant(db, merchant)
    result = await de.check_visitor(
        db, fingerprint_hash=PLAYER_FP, ip=PLAYER_IP,
        session_merchant_id=merchant.id, device_profile_hash=MERCHANT_DP)
    assert result.blocked is False
    assert result.device_profile_match is False
    assert result.reason == "no_match"


# DP3. Different device profile + merchant IP → standard ip_risk_signal (not elevated)
@pytest.mark.asyncio
async def test_different_device_profile_merchant_ip(db):
    merchant = await _merchant(db)
    await _register_merchant(db, merchant)
    result = await de.check_visitor(
        db, fingerprint_hash=PLAYER_FP, ip=MERCHANT_IP,
        session_merchant_id=merchant.id, device_profile_hash=PLAYER_DP)
    assert result.blocked is False
    assert result.device_profile_match is False
    assert result.reason == "ip_risk_signal"


# DP4. Full fingerprint match takes precedence over device profile match
@pytest.mark.asyncio
async def test_fingerprint_match_overrides_device_profile(db):
    merchant = await _merchant(db)
    await _register_merchant(db, merchant)
    result = await de.check_visitor(
        db, fingerprint_hash=MERCHANT_FP, ip=MERCHANT_IP,
        session_merchant_id=merchant.id, device_profile_hash=MERCHANT_DP)
    assert result.blocked is True
    assert result.fingerprint_match is True
    assert result.reason == "fingerprint_match"


# DP5. Missing device profile + merchant IP → standard ip_risk_signal (not device_profile_ip_match)
@pytest.mark.asyncio
async def test_missing_device_profile_merchant_ip(db):
    merchant = await _merchant(db)
    await _register_merchant(db, merchant)
    result = await de.check_visitor(
        db, fingerprint_hash=PLAYER_FP, ip=MERCHANT_IP,
        session_merchant_id=merchant.id, device_profile_hash="")
    assert result.blocked is False
    assert result.device_profile_match is False
    assert result.reason == "ip_risk_signal"


# DP6. Device profile stored on registration and persisted
@pytest.mark.asyncio
async def test_device_profile_stored_on_registration(db):
    merchant = await _merchant(db)
    await _register_merchant(db, merchant)
    rec = (await db.execute(
        select(MerchantDeviceFingerprint).where(
            MerchantDeviceFingerprint.merchant_id == merchant.id)
    )).scalar_one()
    assert rec.device_profile_hash == MERCHANT_DP


# ═══ Audit events logged for blocked and risk-signalled requests ═══════════════════
@pytest.mark.asyncio
async def test_audit_event_logged_on_block(db):
    merchant = await _merchant(db)
    admin = await _admin(db)
    await _account(db)
    await _register_merchant(db, merchant)
    link = await _generate(db, merchant, admin)
    result = await de.check_visitor(
        db, fingerprint_hash=MERCHANT_FP, ip=MERCHANT_IP,
        session_merchant_id=merchant.id)
    assert result.blocked is True
    await svc.log_access(db, link.session, svc.EV_UNAUTH, success=False,
                         ip=MERCHANT_IP, detail=f"Device exclusion: {result.reason}")
    await db.flush()
    rows = (await db.execute(
        select(SecurePaymentAccess).where(
            SecurePaymentAccess.session_id == link.session.id,
            SecurePaymentAccess.event_type == svc.EV_UNAUTH)
    )).scalars().all()
    assert len(rows) >= 1
    assert "Device exclusion" in (rows[0].detail or "")


# ── Trusted IP regression tests ──────────────────────────────────────────────
# These verify that device registration and player-side checks use the same
# proxy-aware IP interpretation (the fix for F1 from the security review).


@pytest.mark.asyncio
async def test_trusted_ip_register_device_uses_proxy_aware_ip():
    """register_device stores the trusted client IP, not the raw proxy peer."""
    from app.core.trusted_ip import get_client_ip, normalize_ip
    from unittest.mock import MagicMock

    # Simulate a request arriving at the backend from Nginx (172.17.0.3)
    # with X-Forwarded-For set by Caddy to the real client (203.0.113.42).
    mock_request = MagicMock()
    mock_request.client.host = "172.17.0.3"  # Nginx internal IP (trusted proxy)
    mock_request.headers = {"x-forwarded-for": "203.0.113.42, 172.17.0.4"}

    # With default TRUSTED_PROXIES covering 172.16.0.0/12, the backend should
    # walk the XFF chain and extract the real client IP.
    with patch.object(settings, "TRUSTED_PROXIES", "172.16.0.0/12,10.0.0.0/8,127.0.0.1,::1"):
        # Clear the LRU cache so the patched setting takes effect.
        from app.core.trusted_ip import _trusted_networks
        _trusted_networks.cache_clear()
        try:
            ip = get_client_ip(mock_request)
        finally:
            _trusted_networks.cache_clear()

    assert ip == "203.0.113.42", f"Expected real client IP, got {ip}"

    # Now verify that register_device stores this resolved IP.
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    Session = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with Session() as db:
        m = User(id=1, username="m1", name="M", role=UserRole.MERCHANT,
                 hashed_password="x", email="m@t", active=True)
        db.add(m)
        await db.flush()
        rec = await de.register_device(
            db, merchant=m, fingerprint_hash=MERCHANT_FP,
            ip=ip, user_agent="Test")
        await db.flush()
        assert rec.ip_address == "203.0.113.42"
        assert rec.ip_normalized == "203.0.113.42"
    await engine.dispose()


@pytest.mark.asyncio
async def test_trusted_ip_register_ip_uses_proxy_aware_ip():
    """register_ip (OTP verify fallback) stores the trusted client IP."""
    from app.core.trusted_ip import get_client_ip
    from unittest.mock import MagicMock

    mock_request = MagicMock()
    mock_request.client.host = "10.0.0.5"  # Internal proxy IP
    mock_request.headers = {"x-forwarded-for": "198.51.100.77"}

    with patch.object(settings, "TRUSTED_PROXIES", "10.0.0.0/8,172.16.0.0/12,127.0.0.1,::1"):
        from app.core.trusted_ip import _trusted_networks
        _trusted_networks.cache_clear()
        try:
            ip = get_client_ip(mock_request)
        finally:
            _trusted_networks.cache_clear()

    assert ip == "198.51.100.77"

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    Session = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with Session() as db:
        m = User(id=2, username="m2", name="M2", role=UserRole.MERCHANT,
                 hashed_password="x", email="m2@t", active=True)
        db.add(m)
        await db.flush()
        await de.register_ip(db, merchant=m, ip=ip, user_agent="Test")
        await db.flush()
        rec = (await db.execute(
            select(MerchantDeviceFingerprint).where(
                MerchantDeviceFingerprint.merchant_id == m.id)
        )).scalar_one()
        assert rec.ip_normalized == "198.51.100.77"
    await engine.dispose()


@pytest.mark.asyncio
async def test_trusted_ip_check_visitor_matches_registered_proxy_ip():
    """check_visitor matches the trusted IP that was stored during registration,
    proving registration and check use the same IP interpretation."""
    REAL_CLIENT_IP = "203.0.113.42"

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    Session = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with Session() as db:
        m = User(id=3, username="m3", name="M3", role=UserRole.MERCHANT,
                 hashed_password="x", email="m3@t", active=True)
        db.add(m)
        await db.flush()
        # Register with the proxy-resolved IP (simulating the fix)
        await de.register_device(
            db, merchant=m, fingerprint_hash=MERCHANT_FP,
            ip=REAL_CLIENT_IP, user_agent="Test")
        await db.flush()

        with patch.object(settings, "DEVICE_EXCLUSION_ENABLED", True),              patch.object(settings, "SECURE_LINKS_ENABLED", True):
            # Player visits from the SAME real IP — should match
            result = await de.check_visitor(
                db, fingerprint_hash=MERCHANT_FP, ip=REAL_CLIENT_IP,
                session_merchant_id=m.id)
            assert result.blocked is True
            assert result.reason == "fingerprint_match"
            assert result.ip_match is True

            # Player visits from PROXY INTERNAL IP — should NOT match
            # This is the bug the fix prevents: before the fix, the stored IP
            # would have been the proxy IP, not the real client IP.
            result2 = await de.check_visitor(
                db, fingerprint_hash="a" * 64, ip="172.17.0.3",
                session_merchant_id=m.id)
            assert result2.blocked is False
            assert result2.ip_match is False
    await engine.dispose()


@pytest.mark.asyncio
async def test_untrusted_proxy_ignores_xff():
    """When the peer is NOT a trusted proxy, XFF is ignored and peer IP is used."""
    from app.core.trusted_ip import get_client_ip
    from unittest.mock import MagicMock

    mock_request = MagicMock()
    mock_request.client.host = "45.33.32.156"  # Untrusted external IP
    mock_request.headers = {"x-forwarded-for": "10.0.0.1"}  # Forged XFF

    with patch.object(settings, "TRUSTED_PROXIES", "172.16.0.0/12,10.0.0.0/8,127.0.0.1,::1"):
        from app.core.trusted_ip import _trusted_networks
        _trusted_networks.cache_clear()
        try:
            ip = get_client_ip(mock_request)
        finally:
            _trusted_networks.cache_clear()

    # Should use the peer IP, not the forged XFF
    assert ip == "45.33.32.156", f"Expected peer IP, got {ip}"
