"""Tests for the Secure Payment Link subsystem (corrected workflow).

The corrected workflow integrates secure links into the EXISTING deposit flow:

  * The merchant raises a normal deposit (UPI, BANK, IMPS, NEFT, RTGS) via the standard form.
  * No new ``SECURE_LINK`` deposit type is created.
  * When an Admin assigns a receiving bank account via ``account_submit``, a secure link is
    automatically generated for ELIGIBLE deposit types (the ALLOCATABLE set).
  * CDM and Card deposits never receive a secure link.
  * Secure Bank Distribution (SBD) is strictly READ-ONLY — no account selection, approve, reject,
    revoke, or replace actions.
  * All mutations happen through the normal Admin deposit transaction workflow:
    - ``account_submit`` generates/reissues the link
    - ``/{tx_id}/secure-link/revoke`` revokes the active link
    - ``/{tx_id}/secure-link/reject`` rejects the deposit with a reason
    - ``mark_done`` approves the deposit and completes the session

Properties pinned down here:

  * ``is_eligible_for_secure_link`` accepts only ALLOCATABLE types (UPI, BANK, IMPS, NEFT, RTGS).
  * ``generate_link_for_deposit`` creates an ACTIVE session with encrypted token from day one.
  * ``reissue_link`` revokes the existing session and generates a fresh one.
  * Three-opening cap, device binding, expiry, revoke, CSRF, private-S3 proof and verify all hold.
  * The ``_t()`` serializer annotated with ``_annotate_secure_links`` carries link status and URL.
  * With ``MERCHANT_BANK_REDACTION`` enabled, ``_t()`` strips bank details.
  * The existing (non-secure) deposit workflow is unaffected.

NO PRODUCTION REFERENCE IDS ARE CONSUMED — ``_next_ref`` is patched to a counter.

Run from the backend directory:

    python -m pytest tests/test_secure_payments.py -v
"""
from __future__ import annotations

import asyncio
import base64
import json
import os
from datetime import date, datetime, timedelta
from types import SimpleNamespace

import pytest
import pytest_asyncio
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool



from app.api.routes import transactions as txr
from app.api.routes import secure_payments as spr
from app.db.session import Base
from app.models.models import (
    AccountMaster, AccountType, Notification, SecurePaymentAccess, SecurePaymentSession,
    Transaction, TxStatus, TxType, User, UserRole,
)
from app.schemas.schemas import SecureProofSubmit
from app.services import secure_payments as svc

PNG = "data:image/png;base64," + base64.b64encode(b"screenshot").decode()
_deposit_counter = {"n": 0}


# ── Fixtures ───────────────────────────────────────────────────────────────────────────────────
_TEST_DB_URL = os.environ.get("TEST_DATABASE_URL", "")
_pg_engine = None
_pg_Session = None

async def _ensure_pg():
    global _pg_engine, _pg_Session
    if _pg_engine is None:
        _pg_engine = create_async_engine(_TEST_DB_URL, poolclass=NullPool)
        async with _pg_engine.begin() as conn:
            await conn.run_sync(Base.metadata.drop_all)
            await conn.run_sync(Base.metadata.create_all)
        _pg_Session = async_sessionmaker(_pg_engine, class_=AsyncSession, expire_on_commit=False)

@pytest_asyncio.fixture
async def db():
    if _TEST_DB_URL:
        await _ensure_pg()
        session = _pg_Session()
        yield session
        # asyncpg's protocol state may be inconsistent after multiple ORM
        # flushes through SQLAlchemy's greenlet bridge, preventing explicit
        # ROLLBACK.  Invalidate the underlying connection (closes the TCP
        # socket) so the PG server rolls back the transaction on disconnect.
        conn = await session.connection()
        await conn.invalidate()
        await session.close()
    else:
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
def enable_secure_links(monkeypatch):
    from app.core.config import settings
    monkeypatch.setattr(settings, "SECURE_LINKS_ENABLED", True)
    monkeypatch.setattr(settings, "SECURE_LINK_BASE_URL", "https://pay.test.local")
    monkeypatch.setattr(settings, "SECURE_LINK_TTL_MINUTES", 15)
    monkeypatch.setattr(settings, "SECURE_LINK_MAX_OPENINGS", 3)
    monkeypatch.setattr(settings, "SECURE_LINK_REFRESH_GRACE_SECONDS", 45)
    monkeypatch.setattr(settings, "MERCHANT_BANK_REDACTION", False)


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
        created_time="10:00:00", highest_credit=credit, highest_debit=50000.0,
        # Demo limit model (2026-09-23): highest_* are PER-TRANSACTION caps; the cumulative daily
        # ceilings live in bank_daily_*_limit, which the allocation engine (and the secure-payment
        # account selection that defers to it) checks. Set them so the account is eligible on demo.
        bank_daily_credit_limit=credit, bank_daily_debit_limit=50000.0)
    db.add(acc); await db.flush(); return acc


async def _deposit(db, merchant, amount=5000.0, deposit_type="UPI", member="Player123"):
    """Create a standard DEPOSIT_REQUEST transaction (simulates create_deposit)."""
    _deposit_counter["n"] += 1
    now = datetime.utcnow()
    tx = Transaction(
        ref=f"DEP{_deposit_counter['n']:06d}",
        type=TxType.DEPOSIT_REQUEST,
        amount=amount,
        merchant_id=merchant.id,
        merchant_name=merchant.name,
        member_name=member,
        member_id=f"MBR-{member}",
        deposit_type=deposit_type,
        status=TxStatus.ACCOUNT_REQUESTED,
        tx_date=date.today(),
        tx_time=now.strftime("%H:%M:%S"),
        created_at=now,
    )
    db.add(tx); await db.flush(); return tx


async def _generate(db, merchant, admin, amount=5000.0, deposit_type="UPI",
                    player="Player123", account_ref="ACC1"):
    """Full happy path: create deposit, generate secure link."""
    tx = await _deposit(db, merchant, amount=amount, deposit_type=deposit_type, member=player)
    acc = (await db.execute(
        select(AccountMaster).where(AccountMaster.reference_number == account_ref)
    )).scalar_one()
    result = await svc.generate_link_for_deposit(
        db, tx, acc, admin=admin, ttl_minutes=15, max_openings=3)
    return SimpleNamespace(session=result.session, transaction=tx, raw_token=result.raw_token)


async def _activate(db, token, cookie=None, now=None):
    return await svc.activate(db, raw_token=token, device_cookie=cookie, ip="1.2.3.4",
                              user_agent="Mozilla/5.0 Chrome", now=now, grace_seconds=45)


# ═══ 1. Eligibility — only ALLOCATABLE deposit types ═══════════════════════════════════════════
@pytest.mark.asyncio
async def test_eligible_types_match_allocatable(db):
    merchant = await _merchant(db)
    for dep_type in ("UPI", "BANK", "IMPS", "NEFT", "RTGS"):
        tx = await _deposit(db, merchant, deposit_type=dep_type)
        assert svc.is_eligible_for_secure_link(tx), f"{dep_type} should be eligible"


@pytest.mark.asyncio
async def test_ineligible_types_rejected(db):
    merchant = await _merchant(db)
    for dep_type in ("CDM", "CARD", "CREDIT_CARD", "DEBIT_CARD", "CASH", "CRYPTO"):
        tx = await _deposit(db, merchant, deposit_type=dep_type)
        assert not svc.is_eligible_for_secure_link(tx), f"{dep_type} should NOT be eligible"


@pytest.mark.asyncio
async def test_eligibility_requires_feature_flag(db, monkeypatch):
    from app.core.config import settings
    monkeypatch.setattr(settings, "SECURE_LINKS_ENABLED", False)
    merchant = await _merchant(db)
    tx = await _deposit(db, merchant, deposit_type="UPI")
    assert not svc.is_eligible_for_secure_link(tx)


@pytest.mark.asyncio
async def test_withdrawal_never_eligible(db):
    merchant = await _merchant(db)
    tx = Transaction(
        ref="WD000001", type=TxType.WITHDRAWAL_REQUEST, amount=1000.0,
        merchant_id=merchant.id, merchant_name=merchant.name, deposit_type="BANK",
        status=TxStatus.ACCOUNT_REQUESTED, tx_date=date.today(), tx_time="10:00:00",
        created_at=datetime.utcnow())
    db.add(tx); await db.flush()
    assert not svc.is_eligible_for_secure_link(tx)


# ═══ 2. Link generation (via generate_link_for_deposit) ═══════════════════════════════════════
@pytest.mark.asyncio
async def test_generate_link_produces_active_session(db):
    merchant = await _merchant(db); admin = await _admin(db)
    await _account(db, "ACC1")
    gen = await _generate(db, merchant, admin)
    assert gen.session.status == svc.ACTIVE
    assert gen.session.account_ref == "ACC1"
    assert gen.session.link_token and gen.session.token_hash
    assert gen.session.expires_at is not None
    assert gen.raw_token  # raw token returned for URL construction


@pytest.mark.asyncio
async def test_link_token_sealed_at_rest_and_recovered_for_url(db, monkeypatch):
    from cryptography.fernet import Fernet
    from app.core.config import settings
    from app.core import secure_links as _sl
    monkeypatch.setattr(settings, "SECURE_LINK_ENC_KEY", Fernet.generate_key().decode())
    monkeypatch.setattr(_sl, "_fernet_inst", None)
    monkeypatch.setattr(settings, "SECURE_LINK_BASE_URL", "https://demo-secure.win365jackpot.com")
    merchant = await _merchant(db); admin = await _admin(db); await _account(db, "ACC1")
    gen = await _generate(db, merchant, admin)
    assert gen.session.link_token.startswith("enc:v1:")
    assert gen.raw_token not in gen.session.link_token
    view = svc.serialize_merchant(gen.session, gen.transaction)
    assert view["link"].endswith(gen.raw_token)
    assert view["link"].startswith("https://demo-secure.win365jackpot.com/pay/")


@pytest.mark.asyncio
async def test_unrecoverable_token_yields_no_link_and_never_regenerates(db, monkeypatch):
    from cryptography.fernet import Fernet
    from app.core.config import settings
    from app.core import secure_links as _sl
    monkeypatch.setattr(settings, "SECURE_LINK_ENC_KEY", Fernet.generate_key().decode())
    monkeypatch.setattr(_sl, "_fernet_inst", None)
    merchant = await _merchant(db); admin = await _admin(db); await _account(db, "ACC1")
    gen = await _generate(db, merchant, admin)
    sealed, hash_before = gen.session.link_token, gen.session.token_hash
    monkeypatch.setattr(settings, "SECURE_LINK_ENC_KEY", Fernet.generate_key().decode())
    monkeypatch.setattr(_sl, "_fernet_inst", None)
    assert svc.serialize_merchant(gen.session, gen.transaction)["link"] is None
    assert gen.session.link_token == sealed and gen.session.token_hash == hash_before


@pytest.mark.asyncio
async def test_generate_preserves_deposit_type(db):
    merchant = await _merchant(db); admin = await _admin(db)
    await _account(db, "ACC1")
    gen = await _generate(db, merchant, admin, deposit_type="IMPS")
    assert gen.transaction.deposit_type == "IMPS"  # NOT "SECURE_LINK"


@pytest.mark.asyncio
async def test_generate_creates_audit_trail(db):
    merchant = await _merchant(db); admin = await _admin(db)
    await _account(db, "ACC1")
    gen = await _generate(db, merchant, admin)
    events = (await db.execute(
        select(SecurePaymentAccess.event_type)
        .where(SecurePaymentAccess.session_id == gen.session.id)
        .order_by(SecurePaymentAccess.id.asc())
    )).scalars().all()
    assert svc.EV_REQUEST in events
    assert svc.EV_ACCOUNT in events
    assert svc.EV_GENERATED in events


@pytest.mark.asyncio
async def test_generate_notifies_admins(db):
    merchant = await _merchant(db); admin = await _admin(db)
    await _account(db, "ACC1")
    await _generate(db, merchant, admin)
    notes = (await db.execute(select(Notification).where(Notification.user_id == admin.id))).scalars().all()
    assert any("secure link generated" in n.message.lower() for n in notes)


# ═══ 3. Reissue (revoke + generate fresh) ════════════════════════════════════════════════════
@pytest.mark.asyncio
async def test_reissue_revokes_old_and_creates_new(db):
    merchant = await _merchant(db); admin = await _admin(db)
    await _account(db, "ACC1"); await _account(db, "ACC2")
    gen = await _generate(db, merchant, admin, account_ref="ACC1")
    old_id = gen.session.id
    await _activate(db, gen.raw_token, None)  # original has an opening event

    acc2 = (await db.execute(
        select(AccountMaster).where(AccountMaster.reference_number == "ACC2")
    )).scalar_one()
    result = await svc.reissue_link(
        db, gen.transaction, acc2, admin=admin, reason="ACC1 offline", ttl_minutes=15, max_openings=3)
    new_session = result.session
    new_token = result.raw_token

    # Original is revoked; new session is active on a different account.
    await db.refresh(gen.session)
    assert gen.session.status == svc.REVOKED
    assert new_session.id != old_id
    assert new_session.transaction_id == gen.transaction.id
    assert new_session.account_ref == "ACC2" and new_session.status == svc.ACTIVE
    assert new_token != gen.raw_token

    # Separate access histories.
    old_events = (await db.execute(select(SecurePaymentAccess.event_type)
                  .where(SecurePaymentAccess.session_id == old_id))).scalars().all()
    new_events = (await db.execute(select(SecurePaymentAccess.event_type)
                  .where(SecurePaymentAccess.session_id == new_session.id))).scalars().all()
    assert svc.EV_PAGE in old_events and svc.EV_REPLACED in old_events
    assert svc.EV_PAGE not in new_events and svc.EV_GENERATED in new_events

    # Old token no longer works.
    with pytest.raises(svc.SecureLinkError):
        await _activate(db, gen.raw_token, None)


@pytest.mark.asyncio
async def test_reissue_does_not_duplicate_deposit(db):
    merchant = await _merchant(db); admin = await _admin(db)
    await _account(db, "ACC1"); await _account(db, "ACC2")
    gen = await _generate(db, merchant, admin, account_ref="ACC1")
    acc2 = (await db.execute(
        select(AccountMaster).where(AccountMaster.reference_number == "ACC2")
    )).scalar_one()
    await svc.reissue_link(db, gen.transaction, acc2, admin=admin, reason="x", ttl_minutes=15, max_openings=3)
    # Two sessions, but still exactly ONE deposit transaction.
    txs = (await db.execute(select(Transaction).where(Transaction.type == TxType.DEPOSIT_REQUEST))).scalars().all()
    assert len(txs) == 1
    sessions = (await db.execute(select(SecurePaymentSession))).scalars().all()
    assert len(sessions) == 2


# ═══ 4. Player sees admin-selected account ═══════════════════════════════════════════════════
@pytest.mark.asyncio
async def test_player_sees_admin_selected_account(db):
    merchant = await _merchant(db); admin = await _admin(db)
    await _account(db, "ACC1")
    gen = await _generate(db, merchant, admin)
    r1 = await _activate(db, gen.raw_token, None)
    det = await svc.release_details(db, raw_token=gen.raw_token, device_cookie=r1.device_secret)
    assert det["accountNumber"] == "ACACC10099" and det["ifsc"] == "HDFC0001234"


# ═══ 5. Player security: openings / refresh / device / details / expiry / revoke ═══════════════
@pytest.mark.asyncio
async def test_validate_does_not_consume_opening(db):
    merchant = await _merchant(db); admin = await _admin(db)
    await _account(db)
    gen = await _generate(db, merchant, admin)
    for _ in range(5):
        pub = await svc.validate(db, gen.raw_token)
    assert pub["openingCount"] == 0 and pub["alreadyBound"] is False


@pytest.mark.asyncio
async def test_three_openings_then_blocked(db):
    merchant = await _merchant(db); admin = await _admin(db)
    await _account(db)
    gen = await _generate(db, merchant, admin)
    t0 = datetime.utcnow()
    r1 = await _activate(db, gen.raw_token, None, now=t0)
    cookie = r1.device_secret
    r2 = await _activate(db, gen.raw_token, cookie, now=t0 + timedelta(minutes=1))
    r3 = await _activate(db, gen.raw_token, cookie, now=t0 + timedelta(minutes=2))
    assert (r1.opening_number, r2.opening_number, r3.opening_number) == (1, 2, 3)
    with pytest.raises(svc.SecureLinkError) as e:
        await _activate(db, gen.raw_token, cookie, now=t0 + timedelta(minutes=3))
    assert e.value.code == "max_openings"


@pytest.mark.asyncio
async def test_refresh_within_grace_does_not_consume(db):
    merchant = await _merchant(db); admin = await _admin(db)
    await _account(db)
    gen = await _generate(db, merchant, admin)
    t0 = datetime.utcnow()
    r1 = await _activate(db, gen.raw_token, None, now=t0)
    r = await _activate(db, gen.raw_token, r1.device_secret, now=t0 + timedelta(seconds=10))
    assert r.refreshed is True and gen.session.opening_count == 1


@pytest.mark.asyncio
async def test_other_device_blocked(db):
    merchant = await _merchant(db); admin = await _admin(db)
    await _account(db)
    gen = await _generate(db, merchant, admin)
    t0 = datetime.utcnow()
    await _activate(db, gen.raw_token, None, now=t0)
    with pytest.raises(svc.SecureLinkError) as e:
        await _activate(db, gen.raw_token, "other-device", now=t0 + timedelta(minutes=1))
    assert e.value.code == "wrong_device" and gen.session.opening_count == 1


@pytest.mark.asyncio
async def test_details_require_activation_and_device(db):
    merchant = await _merchant(db); admin = await _admin(db)
    await _account(db)
    gen = await _generate(db, merchant, admin)
    with pytest.raises(svc.SecureLinkError):
        await svc.release_details(db, raw_token=gen.raw_token, device_cookie=None)
    r1 = await _activate(db, gen.raw_token, None)
    det = await svc.release_details(db, raw_token=gen.raw_token, device_cookie=r1.device_secret)
    assert det["accountNumber"] == "ACACC10099" and gen.session.opening_count == 1


@pytest.mark.asyncio
async def test_link_expires_after_ttl(db):
    merchant = await _merchant(db); admin = await _admin(db)
    await _account(db)
    gen = await _generate(db, merchant, admin)
    later = gen.session.expires_at + timedelta(seconds=1)
    assert (await svc.validate(db, gen.raw_token, now=later))["status"] == svc.EXPIRED
    with pytest.raises(svc.SecureLinkError):
        await _activate(db, gen.raw_token, None, now=later)


@pytest.mark.asyncio
async def test_revoked_link_refused(db):
    merchant = await _merchant(db); admin = await _admin(db)
    await _account(db)
    gen = await _generate(db, merchant, admin)
    await svc.revoke(db, gen.session, by=admin.name, reason="fraud")
    with pytest.raises(svc.SecureLinkError) as e:
        await _activate(db, gen.raw_token, None)
    assert e.value.code == "revoked"


# ═══ 6. Proof submission + verify ════════════════════════════════════════════════════════════
async def _submitted(db, merchant, admin):
    gen = await _generate(db, merchant, admin)
    r1 = await _activate(db, gen.raw_token, None)
    await svc.submit_proof(db, raw_token=gen.raw_token, device_cookie=r1.device_secret,
                           csrf_header=r1.csrf_token, utr="UTR1", proof_values=[PNG])
    return gen


@pytest.mark.asyncio
async def test_submit_proof_flow_blocks_further_access(db):
    merchant = await _merchant(db); admin = await _admin(db)
    await _account(db)
    gen = await _generate(db, merchant, admin)
    r1 = await _activate(db, gen.raw_token, None)
    det = await svc.release_details(db, raw_token=gen.raw_token, device_cookie=r1.device_secret)
    out = await svc.submit_proof(db, raw_token=gen.raw_token, device_cookie=r1.device_secret,
                                 csrf_header=det["csrfToken"], utr="UTR9", proof_values=[PNG])
    assert out["status"] == svc.PROOF_SUBMITTED
    with pytest.raises(svc.SecureLinkError):
        await svc.release_details(db, raw_token=gen.raw_token, device_cookie=r1.device_secret)


@pytest.mark.asyncio
async def test_submit_proof_requires_csrf_utr_image(db):
    merchant = await _merchant(db); admin = await _admin(db)
    await _account(db)
    gen = await _generate(db, merchant, admin)
    r1 = await _activate(db, gen.raw_token, None)
    with pytest.raises(svc.SecureLinkError) as e:
        await svc.submit_proof(db, raw_token=gen.raw_token, device_cookie=r1.device_secret,
                               csrf_header="wrong", utr="U1", proof_values=[PNG])
    assert e.value.code == "csrf"
    with pytest.raises(svc.SecureLinkError):
        await svc.submit_proof(db, raw_token=gen.raw_token, device_cookie=r1.device_secret,
                               csrf_header=r1.csrf_token, utr="", proof_values=[PNG])
    with pytest.raises(svc.SecureLinkError):
        await svc.submit_proof(db, raw_token=gen.raw_token, device_cookie=r1.device_secret,
                               csrf_header=r1.csrf_token, utr="U1", proof_values=[])


@pytest.mark.asyncio
async def test_proof_stored_privately_on_s3_when_enabled(db, monkeypatch):
    from app.core import storage
    uploaded = {}
    monkeypatch.setattr(storage, "is_enabled", lambda: True)
    monkeypatch.setattr(storage, "object_exists", lambda key: False)
    monkeypatch.setattr(storage, "put", lambda key, up: uploaded.setdefault("key", key) or key)
    merchant = await _merchant(db); admin = await _admin(db)
    await _account(db)
    gen = await _generate(db, merchant, admin)
    r1 = await _activate(db, gen.raw_token, None)
    await svc.submit_proof(db, raw_token=gen.raw_token, device_cookie=r1.device_secret,
                           csrf_header=r1.csrf_token, utr="U1", proof_values=[PNG])
    stored = json.loads(gen.session.submitted_proofs)
    assert uploaded and stored[0].startswith("storage://")


@pytest.mark.asyncio
async def test_verify_approve_completes_session(db):
    merchant = await _merchant(db); admin = await _admin(db)
    await _account(db)
    gen = await _submitted(db, merchant, admin)
    await svc.verify(db, gen.session, decision="approve", remark="ok", actor=admin)
    tx = (await db.execute(select(Transaction).where(Transaction.id == gen.session.transaction_id))).scalar_one()
    assert tx.status == TxStatus.DEPOSITED and gen.session.status == svc.COMPLETED


@pytest.mark.asyncio
async def test_verify_reject_requires_remark(db):
    merchant = await _merchant(db); admin = await _admin(db)
    await _account(db)
    gen = await _submitted(db, merchant, admin)
    with pytest.raises(svc.SecureLinkError):
        await svc.verify(db, gen.session, decision="reject", remark="", actor=admin)
    await svc.verify(db, gen.session, decision="reject", remark="UTR not found", actor=admin)
    tx = (await db.execute(select(Transaction).where(Transaction.id == gen.session.transaction_id))).scalar_one()
    assert tx.status == TxStatus.REJECTED and tx.reject_reason == "UTR not found"


@pytest.mark.asyncio
async def test_verify_rejects_non_proof_submitted_session(db):
    """verify() must reject sessions not in PROOF_SUBMITTED state."""
    merchant = await _merchant(db); admin = await _admin(db)
    await _account(db)
    gen = await _generate(db, merchant, admin)
    # Session is ACTIVE — no proof yet
    with pytest.raises(svc.SecureLinkError, match="ACTIVE"):
        await svc.verify(db, gen.session, decision="approve", remark="ok", actor=admin)


@pytest.mark.asyncio
async def test_revoke_rejects_completed_session(db):
    """revoke() must refuse on COMPLETED sessions."""
    merchant = await _merchant(db); admin = await _admin(db)
    await _account(db)
    gen = await _submitted(db, merchant, admin)
    await svc.verify(db, gen.session, decision="approve", remark="ok", actor=admin)
    assert gen.session.status == svc.COMPLETED
    with pytest.raises(svc.SecureLinkError, match="completed or rejected"):
        await svc.revoke(db, gen.session, by=admin.name, reason="too late")


@pytest.mark.asyncio
async def test_revoke_rejects_rejected_session(db):
    """revoke() must refuse on REJECTED sessions."""
    merchant = await _merchant(db); admin = await _admin(db)
    await _account(db)
    gen = await _submitted(db, merchant, admin)
    await svc.verify(db, gen.session, decision="reject", remark="bad proof", actor=admin)
    assert gen.session.status == svc.REJECTED
    with pytest.raises(svc.SecureLinkError, match="completed or rejected"):
        await svc.revoke(db, gen.session, by=admin.name, reason="too late")


# ═══ 7. Transaction serializer: secure link annotation + redaction ═══════════════════════════
@pytest.mark.asyncio
async def test_annotate_populates_secure_link_info(db):
    merchant = await _merchant(db); admin = await _admin(db)
    await _account(db, "ACC1")
    gen = await _generate(db, merchant, admin)
    await txr._annotate_secure_links(db, [gen.transaction])
    info = getattr(gen.transaction, '_secure_link_info', None)
    assert info is not None
    assert info["id"] == gen.session.id
    assert info["status"] == svc.ACTIVE
    assert "/pay/" in info["url"]


@pytest.mark.asyncio
async def test_t_includes_secure_link_fields_when_annotated(db):
    merchant = await _merchant(db); admin = await _admin(db)
    await _account(db, "ACC1")
    gen = await _generate(db, merchant, admin)
    # Reload from DB so all column-properties (like has_admin_bank_image) are populated.
    tx = (await db.execute(select(Transaction).where(Transaction.id == gen.transaction.id))).scalar_one()
    await txr._annotate_secure_links(db, [tx])
    d = txr._t(tx, full=False)
    assert d["secureLinkId"] == gen.session.id
    assert d["secureLinkStatus"] == svc.ACTIVE
    assert d["secureLinkUrl"] is not None


@pytest.mark.asyncio
async def test_t_redacts_unconditionally_for_merchant(db):
    """Merchant redaction is unconditional when annotation carries redact=True — no config flag."""
    merchant = await _merchant(db); admin = await _admin(db)
    await _account(db, "ACC1")
    gen = await _generate(db, merchant, admin)
    gen.transaction.admin_bank_details = "HDFC Bank - 1234"
    gen.transaction.admin_utr = "UTR123"
    gen.transaction.approved_by = "admin"
    gen.transaction.processed_by = "admin"
    gen.transaction.reject_reason = "bad proof"
    await db.flush()
    tx = (await db.execute(select(Transaction).where(Transaction.id == gen.transaction.id))).scalar_one()
    # Merchant view: redact=True strips ALL sensitive fields
    await txr._annotate_secure_links(db, [tx], redact=True)
    d = txr._t(tx, full=False)
    assert d["adminBankDetails"] is None
    assert d["adminBankImage"] is None
    assert d["hasAdminBankImage"] is False
    assert d["adminUtr"] is None
    assert d["approvedBy"] is None
    assert d["processedBy"] is None
    assert d["rejectReason"] is None


@pytest.mark.asyncio
async def test_t_does_not_redact_for_admin(db):
    """Admin annotation (redact=False, the default) leaves secure-link-redactable fields visible."""
    merchant = await _merchant(db); admin = await _admin(db)
    await _account(db, "ACC1")
    gen = await _generate(db, merchant, admin)
    gen.transaction.admin_bank_details = "HDFC Bank - 1234"
    gen.transaction.admin_utr = "UTR123"
    await db.flush()
    tx = (await db.execute(select(Transaction).where(Transaction.id == gen.transaction.id))).scalar_one()
    # redact=False keeps the secure-link-redactable fields visible (contrast
    # test_t_redacts_unconditionally_for_merchant). adminUtr is the clean signal: a secure link is only ever
    # issued for an allocatable deposit — an Account Details Image type — so _t never emits the
    # bank TEXT here regardless of redaction; the Admin sees it only via get_transaction_detail.
    await txr._annotate_secure_links(db, [tx], redact=False)
    d = txr._t(tx, full=False)
    assert d["adminUtr"] == "UTR123"
    assert d["adminBankDetails"] is None  # withheld by the Account Details Image rule, not redaction


@pytest.mark.asyncio
async def test_t_does_not_redact_without_annotation(db):
    merchant = await _merchant(db)
    # CASH is not an Account Details Image deposit type, so _t emits the bank TEXT. (For an
    # allocatable type the text is withheld regardless of annotation — a separate rule — which
    # would mask what this test is about.)
    tx = await _deposit(db, merchant, deposit_type="CASH")
    tx.admin_bank_details = "HDFC Bank - 1234"
    await db.flush()
    # Reload from DB.
    tx = (await db.execute(select(Transaction).where(Transaction.id == tx.id))).scalar_one()
    d = txr._t(tx, full=False)
    assert d.get("secureLinkId") is None  # no annotation → no secure link fields
    assert d["adminBankDetails"] == "HDFC Bank - 1234"  # bank details preserved


# ═══ 8. SBD read-only: removed routes 404 ════════════════════════════════════════════════════
def test_sbd_routes_are_read_only():
    """The admin router should NOT contain mutation endpoints — no select-account, replace,
    revoke, or verify at the route level."""
    route_paths = [r.path for r in spr.admin_router.routes]
    assert "/{session_id}/select-account" not in route_paths
    assert "/{session_id}/replace" not in route_paths
    assert "/{session_id}/revoke" not in route_paths
    assert "/{session_id}/verify" not in route_paths


def test_no_merchant_create_route():
    """The player router should NOT contain the merchant create endpoint."""
    route_paths = [r.path for r in spr.router.routes]
    assert "/create" not in route_paths


# ═══ 9. Feature gate ═══════════════════════════════════════════════════════════════════════════
def test_disabled_feature_404s():
    from app.core.config import settings
    orig = settings.SECURE_LINKS_ENABLED
    settings.SECURE_LINKS_ENABLED = False
    try:
        with pytest.raises(Exception) as e:
            spr.require_enabled()
        assert getattr(e.value, "status_code", None) == 404
    finally:
        settings.SECURE_LINKS_ENABLED = orig


# ═══ 10. Lookup helpers ═══════════════════════════════════════════════════════════════════════
@pytest.mark.asyncio
async def test_get_active_session_for_tx(db):
    merchant = await _merchant(db); admin = await _admin(db)
    await _account(db)
    gen = await _generate(db, merchant, admin)
    found = await svc.get_active_session_for_tx(db, gen.transaction.id)
    assert found is not None and found.id == gen.session.id
    # Revoke it — no active session should remain.
    await svc.revoke(db, gen.session, by=admin.name, reason="test")
    found2 = await svc.get_active_session_for_tx(db, gen.transaction.id)
    assert found2 is None


@pytest.mark.asyncio
async def test_get_session_for_tx_returns_latest(db):
    merchant = await _merchant(db); admin = await _admin(db)
    await _account(db, "ACC1"); await _account(db, "ACC2")
    gen = await _generate(db, merchant, admin, account_ref="ACC1")
    # Reissue to create a second session.
    acc2 = (await db.execute(
        select(AccountMaster).where(AccountMaster.reference_number == "ACC2")
    )).scalar_one()
    result = await svc.reissue_link(db, gen.transaction, acc2, admin=admin, reason="x",
                                    ttl_minutes=15, max_openings=3)
    latest = await svc.get_session_for_tx(db, gen.transaction.id)
    assert latest is not None and latest.id == result.session.id


# ═══ 11. Normal deposit still works (no secure session created) ═════════════════════════════
@pytest.mark.asyncio
async def test_normal_deposit_has_no_secure_session(db):
    merchant = await _merchant(db)
    await _account(db)
    tx = await _deposit(db, merchant, deposit_type="BANK")
    # No link generation without an explicit call — the session table stays empty.
    session = await svc.get_session_for_tx(db, tx.id)
    assert session is None


@pytest.mark.asyncio
async def test_cdm_deposit_not_eligible(db):
    merchant = await _merchant(db)
    tx = await _deposit(db, merchant, deposit_type="CDM")
    assert not svc.is_eligible_for_secure_link(tx)


@pytest.mark.asyncio
async def test_card_deposit_not_eligible(db):
    merchant = await _merchant(db)
    for card_type in ("CARD", "CREDIT_CARD", "DEBIT_CARD"):
        tx = await _deposit(db, merchant, deposit_type=card_type)
        assert not svc.is_eligible_for_secure_link(tx), f"{card_type} should not be eligible"


# ═══ 12. Accounting status semantics ════════════════════════════════════════════════════════
def test_accounting_status_semantics():
    """Approved secure deposits count toward completed totals; rejected ones never do."""
    assert TxStatus.DEPOSITED in txr._COMPLETED_STATUSES
    assert TxStatus.REJECTED not in txr._COMPLETED_STATUSES


# ═══ 13. Token encryption ═══════════════════════════════════════════════════════════════════
@pytest.mark.asyncio
async def test_token_is_encrypted_when_key_set(db, monkeypatch):
    from cryptography.fernet import Fernet as _Fernet
    from app.core import secure_links as sl
    _f = _Fernet(_Fernet.generate_key())
    monkeypatch.setattr(sl, "_get_fernet", lambda: _f)
    merchant = await _merchant(db); admin = await _admin(db)
    await _account(db)
    gen = await _generate(db, merchant, admin)
    assert gen.session.link_token.startswith("enc:v1:")
    decrypted = sl.decrypt_token(gen.session.link_token)
    assert decrypted == gen.raw_token


def test_plaintext_fallback_when_no_key():
    from app.core import secure_links as sl
    raw = sl.new_token()
    stored = sl.encrypt_token(raw)
    recovered = sl.decrypt_token(stored)
    assert recovered == raw
