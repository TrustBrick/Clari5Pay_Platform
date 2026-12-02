"""Tests for the Secure Payment Link subsystem (Admin-selected receiving account).

The merchant raises a deposit request with only a player reference + amount. NO account is chosen
and NO link exists until an ADMIN manually selects the receiving bank account and generates the
link. The player then opens the link and is shown exactly the Admin-selected account's details.

Properties pinned down here:

  * Merchant create produces a PENDING_ACCOUNT session with no token, no account and no link; the
    merchant can never select or see the account.
  * Admin can select only an ACTIVE, sufficiently-funded account; selection under a row lock means
    two Admins cannot assign conflicting accounts (the second is rejected).
  * The account cannot change after the link is generated — a replacement is a fresh, independent
    session that preserves the original's audit history.
  * The player is shown the Admin-selected account; the merchant never sees bank details/proofs.
  * Three-opening cap, device binding, expiry, revoke, CSRF, private-S3 proof and verify all hold.
  * The existing (non-secure) deposit workflow is unaffected.

NO PRODUCTION REFERENCE IDS ARE CONSUMED — `_next_ref` is patched to a counter.

Run from the backend directory:

    python -m pytest tests/test_secure_payments.py -v
"""
from __future__ import annotations

import base64
import json
from datetime import date, datetime, timedelta
from types import SimpleNamespace

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.api.routes import transactions as txr
from app.api.routes import secure_payments as spr
from app.db.session import Base
from app.models.models import (
    AccountMaster, AccountType, Notification, SecurePaymentAccess, SecurePaymentSession,
    Transaction, TxStatus, TxType, User, UserRole,
)
from app.schemas.schemas import (
    SecureAccountSelect, SecureLinkCreate, SecureProofSubmit, SecureReplace, SecureRevoke, SecureVerify,
)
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


async def _create(db, merchant, amount=5000.0, player="Player123"):
    """Merchant-side create: a PENDING_ACCOUNT session, NO account, NO link."""
    return await svc.create_session(db, merchant=merchant, player_reference=player,
                                    amount=amount, max_openings=3)


async def _generate(db, merchant, admin, amount=5000.0, player="Player123", account_ref="ACC1"):
    """Full happy path: merchant creates, Admin selects the account → link generated."""
    res = await _create(db, merchant, amount=amount, player=player)
    raw = await svc.select_account(db, res.session, account_ref=account_ref, admin=admin, ttl_minutes=15)
    return SimpleNamespace(session=res.session, transaction=res.transaction, raw_token=raw)


async def _activate(db, token, cookie=None, now=None):
    return await svc.activate(db, raw_token=token, device_cookie=cookie, ip="1.2.3.4",
                              user_agent="Mozilla/5.0 Chrome", now=now, grace_seconds=45)


# ═══ 1. Merchant create — no account, no link, no selection ═══════════════════════════════════════
@pytest.mark.asyncio
async def test_merchant_create_has_no_account_or_link(db):
    merchant = await _merchant(db)
    await _account(db)
    res = await _create(db, merchant)
    assert res.session.status == svc.PENDING_ACCOUNT
    assert res.session.account_ref is None and res.session.account_snapshot is None
    assert res.session.token_hash is None and res.session.link_token is None
    view = svc.serialize_merchant(res.session, res.transaction)
    assert view["link"] is None and view["status"] == "PENDING_ACCOUNT"


@pytest.mark.asyncio
async def test_create_route_returns_no_link(db):
    merchant = await _merchant(db)
    out = await spr.create_link(SecureLinkCreate(playerReference="P1", amount=2500.0), db, merchant)
    assert out["link"] is None and out["status"] == "PENDING_ACCOUNT"
    assert "accountNumber" not in out and "bankDetails" not in out


@pytest.mark.asyncio
async def test_pending_request_is_not_player_accessible(db):
    """Link generation 'fails' without selection: there is no token, so the player cannot reach it."""
    merchant = await _merchant(db)
    await _account(db)
    await _create(db, merchant)
    # A pending session has no token → validate/activate by any token find nothing.
    with pytest.raises(svc.SecureLinkError) as e:
        await svc.validate(db, "anything")
    assert e.value.status_code == 404


# ═══ 2. Admin account selection ═══════════════════════════════════════════════════════════════════
@pytest.mark.asyncio
async def test_admin_selects_eligible_account_generates_link(db):
    merchant = await _merchant(db); admin = await _admin(db)
    await _account(db, "ACC1")
    gen = await _generate(db, merchant, admin)
    assert gen.session.status == svc.ACTIVE
    assert gen.session.account_ref == "ACC1"
    assert gen.session.link_token and gen.session.token_hash
    assert gen.session.expires_at is not None
    # The transaction now carries the admin-selected receiving account (admin-visible).
    tx = (await db.execute(select(Transaction).where(Transaction.id == gen.session.transaction_id))).scalar_one()
    assert tx.admin_ref == "ACC1"


@pytest.mark.asyncio
async def test_link_token_sealed_at_rest_and_recovered_for_url(db, monkeypatch):
    """With an encryption key configured, the stored recoverable token is SEALED (not the raw token),
    yet the merchant/Admin URL still rebuilds the raw token via authorized decryption."""
    from cryptography.fernet import Fernet
    from app.core.config import settings
    monkeypatch.setattr(settings, "SECURE_LINK_ENC_KEY", Fernet.generate_key().decode())
    monkeypatch.setattr(settings, "SECURE_LINK_BASE_URL", "https://demo-secure.win365jackpot.com")
    merchant = await _merchant(db); admin = await _admin(db); await _account(db, "ACC1")
    gen = await _generate(db, merchant, admin)
    # Stored form is ciphertext (tagged), never the raw token.
    assert gen.session.link_token.startswith("enc:v1:")
    assert gen.raw_token not in gen.session.link_token
    # Lookup still works off the hash, and the rebuilt URL carries the raw bearer token.
    view = svc.serialize_merchant(gen.session, gen.transaction)
    assert view["link"].endswith(gen.raw_token)
    assert view["link"].startswith("https://demo-secure.win365jackpot.com/pay/")


@pytest.mark.asyncio
async def test_unrecoverable_token_yields_no_link_and_never_regenerates(db, monkeypatch):
    """A sealed token that cannot be opened (key rotated away / tampered) surfaces as NO link — the
    service must not silently mint a replacement (hash + device binding would then not match)."""
    from cryptography.fernet import Fernet
    from app.core.config import settings
    monkeypatch.setattr(settings, "SECURE_LINK_ENC_KEY", Fernet.generate_key().decode())
    merchant = await _merchant(db); admin = await _admin(db); await _account(db, "ACC1")
    gen = await _generate(db, merchant, admin)
    sealed, hash_before = gen.session.link_token, gen.session.token_hash
    # Rotate the key away from the one that sealed this token.
    monkeypatch.setattr(settings, "SECURE_LINK_ENC_KEY", Fernet.generate_key().decode())
    assert svc.serialize_merchant(gen.session, gen.transaction)["link"] is None
    # Nothing was regenerated: the sealed copy and the lookup hash are unchanged.
    assert gen.session.link_token == sealed and gen.session.token_hash == hash_before


@pytest.mark.asyncio
async def test_inactive_account_cannot_be_selected(db):
    merchant = await _merchant(db); admin = await _admin(db)
    await _account(db, "ACC1", status="INACTIVE")
    res = await _create(db, merchant)
    with pytest.raises(svc.SecureLinkError) as e:
        await svc.select_account(db, res.session, account_ref="ACC1", admin=admin, ttl_minutes=15)
    assert e.value.code == "account_inactive"
    assert res.session.status == svc.PENDING_ACCOUNT  # untouched


@pytest.mark.asyncio
async def test_underfunded_account_cannot_be_selected(db):
    merchant = await _merchant(db); admin = await _admin(db)
    await _account(db, "ACC1", credit=1000.0)   # less than the 5000 request
    res = await _create(db, merchant)
    with pytest.raises(svc.SecureLinkError) as e:
        await svc.select_account(db, res.session, account_ref="ACC1", admin=admin, ttl_minutes=15)
    assert e.value.code == "account_capacity"


@pytest.mark.asyncio
async def test_eligible_accounts_listing(db):
    await _account(db, "ACC1", credit=500000.0)
    await _account(db, "ACC2", status="INACTIVE")
    rows = await svc.list_eligible_accounts(db, 5000.0)
    by_ref = {r["accountRef"]: r for r in rows}
    assert by_ref["ACC1"]["eligible"] is True
    assert by_ref["ACC2"]["eligible"] is False
    # Account number is masked in the selection list.
    assert "•" in by_ref["ACC1"]["accountNumberMasked"]


# ═══ 10. Concurrent / double selection cannot create conflicting assignments ══════════════════════
@pytest.mark.asyncio
async def test_double_selection_is_rejected(db):
    merchant = await _merchant(db); admin = await _admin(db)
    await _account(db, "ACC1"); await _account(db, "ACC2")
    res = await _create(db, merchant)
    await svc.select_account(db, res.session, account_ref="ACC1", admin=admin, ttl_minutes=15)
    # A second selection (e.g. a concurrent Admin) finds the session already ACTIVE and is refused.
    with pytest.raises(svc.SecureLinkError) as e:
        await svc.select_account(db, res.session, account_ref="ACC2", admin=admin, ttl_minutes=15)
    assert e.value.code == "already_selected"
    assert res.session.account_ref == "ACC1"


# ═══ 5/6. Player sees the admin-selected account; merchant never sees bank details ════════════════
@pytest.mark.asyncio
async def test_player_sees_admin_selected_account_merchant_never_does(db):
    merchant = await _merchant(db); admin = await _admin(db)
    await _account(db, "ACC1")
    gen = await _generate(db, merchant, admin)
    r1 = await _activate(db, gen.raw_token, None)
    det = await svc.release_details(db, raw_token=gen.raw_token, device_cookie=r1.device_secret)
    assert det["accountNumber"] == "ACACC10099" and det["ifsc"] == "HDFC0001234"
    # Merchant view never exposes bank details (the link, which contains the token, is expected).
    view = svc.serialize_merchant(gen.session, gen.transaction)
    blob = json.dumps({k: v for k, v in view.items() if k != "link"}).lower()
    for leak in ("acacc10099", "hdfc0001234", "receiving co", "accountnumber", "ifsc"):
        assert leak not in blob
    assert view["link"].endswith(gen.raw_token)  # the shareable link IS available to the merchant


# ═══ 7. Account cannot change after activation ═══════════════════════════════════════════════════
@pytest.mark.asyncio
async def test_account_cannot_change_after_activation(db):
    merchant = await _merchant(db); admin = await _admin(db)
    await _account(db, "ACC1"); await _account(db, "ACC2")
    gen = await _generate(db, merchant, admin)
    await _activate(db, gen.raw_token, None)
    with pytest.raises(svc.SecureLinkError) as e:
        await svc.select_account(db, gen.session, account_ref="ACC2", admin=admin, ttl_minutes=15)
    assert e.value.code == "already_selected"


# ═══ 9. Replacement — new session, separate audit history ═════════════════════════════════════════
@pytest.mark.asyncio
async def test_replacement_preserves_original_and_isolates_history(db):
    merchant = await _merchant(db); admin = await _admin(db)
    await _account(db, "ACC1"); await _account(db, "ACC2")
    gen = await _generate(db, merchant, admin, account_ref="ACC1")
    await _activate(db, gen.raw_token, None)  # original has an opening event

    new_session, new_token = await svc.replace(db, gen.session, account_ref="ACC2", admin=admin,
                                               reason="ACC1 went offline", ttl_minutes=15)
    # Original is revoked and preserved; new session is active on a different account.
    assert gen.session.status == svc.REVOKED
    assert new_session.id != gen.session.id
    assert new_session.transaction_id == gen.session.transaction_id
    assert new_session.account_ref == "ACC2" and new_session.status == svc.ACTIVE
    assert new_token != gen.raw_token
    # Separate access histories.
    old_events = (await db.execute(select(SecurePaymentAccess.event_type)
                  .where(SecurePaymentAccess.session_id == gen.session.id))).scalars().all()
    new_events = (await db.execute(select(SecurePaymentAccess.event_type)
                  .where(SecurePaymentAccess.session_id == new_session.id))).scalars().all()
    assert svc.EV_PAGE in old_events and svc.EV_REPLACED in old_events
    assert svc.EV_PAGE not in new_events and svc.EV_GENERATED in new_events
    # The old token no longer works; the new one does.
    with pytest.raises(svc.SecureLinkError):
        await _activate(db, gen.raw_token, None)


# ═══ Player security: openings / refresh / device / details / expiry / revoke ════════════════════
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


# ═══ Proof submission + verify ════════════════════════════════════════════════════════════════════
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
    tx = (await db.execute(select(Transaction).where(Transaction.id == gen.session.transaction_id))).scalar_one()
    assert tx.status == TxStatus.PENDING_APPROVAL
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
async def test_admin_approve_marks_deposited(db):
    merchant = await _merchant(db); admin = await _admin(db)
    await _account(db)
    gen = await _submitted(db, merchant, admin)
    await spr.admin_verify(gen.session.id, SecureVerify(decision="approve", remark="ok"), db, admin)
    tx = (await db.execute(select(Transaction).where(Transaction.id == gen.session.transaction_id))).scalar_one()
    assert tx.status == TxStatus.DEPOSITED and gen.session.status == svc.COMPLETED


@pytest.mark.asyncio
async def test_admin_reject_requires_remark(db):
    merchant = await _merchant(db); admin = await _admin(db)
    await _account(db)
    gen = await _submitted(db, merchant, admin)
    with pytest.raises(Exception):
        await spr.admin_verify(gen.session.id, SecureVerify(decision="reject", remark=""), db, admin)
    await spr.admin_verify(gen.session.id, SecureVerify(decision="reject", remark="UTR not found"), db, admin)
    tx = (await db.execute(select(Transaction).where(Transaction.id == gen.session.transaction_id))).scalar_one()
    assert tx.status == TxStatus.REJECTED and tx.reject_reason == "UTR not found"


# ═══ Notifications + role gates + regression ══════════════════════════════════════════════════════
@pytest.mark.asyncio
async def test_admin_notified_on_create_and_generation(db):
    merchant = await _merchant(db); admin = await _admin(db)
    await _account(db)
    await _create(db, merchant)   # pending → admins told to select an account
    notes = (await db.execute(select(Notification).where(Notification.user_id == admin.id))).scalars().all()
    assert any("awaiting account selection" in n.message.lower() for n in notes)


@pytest.mark.asyncio
async def test_merchant_cannot_select_account(db):
    """The account-selection endpoints are guarded by the admin-only dependency, so a MERCHANT
    (or any non-admin) is rejected with 403 before any selection logic runs."""
    from app.core.deps import get_current_admin
    merchant = await _merchant(db, uid=7)
    with pytest.raises(Exception) as e:
        await get_current_admin(merchant)
    assert getattr(e.value, "status_code", None) == 403
    # And a merchant-created session never has an account bound by the create path.
    res = await _create(db, merchant)
    assert res.session.account_ref is None


@pytest.mark.asyncio
async def test_supervisor_cannot_create(db):
    sup = await _merchant(db, uid=9, role="SUPERVISOR")
    with pytest.raises(Exception):
        spr._merchant_creator(sup)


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


# ═══ Security audit: the shared transaction serializer never leaks a secure-link account ══════════
@pytest.mark.asyncio
async def test_tx_serializer_redacts_secure_link_fields(db):
    """`_t()` — read by the merchant's own transaction history AND the Admin 'All Transactions'
    page — must expose no receiving account, proof or UTR for a SECURE_LINK row, even though the
    row carries admin_ref for daily-credit accounting."""
    merchant = await _merchant(db); admin = await _admin(db)
    await _account(db, "ACC1")
    gen = await _generate(db, merchant, admin)
    r1 = await _activate(db, gen.raw_token, None)
    await svc.submit_proof(db, raw_token=gen.raw_token, device_cookie=r1.device_secret,
                           csrf_header=r1.csrf_token, utr="UTR777", proof_values=[PNG])
    tx = (await db.execute(select(Transaction).where(Transaction.id == gen.session.transaction_id))).scalar_one()
    assert tx.admin_ref == "ACC1"          # kept on the row for accounting
    # full=False is the list path (and avoids async deferred-image loads in the test); the redaction
    # runs in both modes, and these account/UTR fields are present in list mode when NOT redacted.
    d = txr._t(tx, full=False)
    for k in ("adminRef", "accountNumber", "ifsc", "bank", "accountHolder", "adminBankDetails",
              "allocationSnapshot", "utr", "merchantRef", "adminUpiId"):
        assert d[k] is None, f"_t leaked {k} for a secure-link row"
    assert d["hasAdminBankImage"] is False


# ═══ Phase 2: atomic capacity reservation ═════════════════════════════════════════════════════════
@pytest.mark.asyncio
async def test_selection_reserves_capacity_and_blocks_overcommit(db):
    """Selecting an account tags the deposit with admin_ref, consuming that account's daily credit.
    A second request that would exceed the remaining capacity cannot select the same account."""
    merchant = await _merchant(db); admin = await _admin(db)
    await _account(db, "ACC1", credit=6000.0)   # room for one 5000 deposit, not two
    await _generate(db, merchant, admin, amount=5000.0, player="P-A")   # reserves 5000
    resB = await _create(db, merchant, amount=5000.0, player="P-B")
    with pytest.raises(svc.SecureLinkError) as e:
        await svc.select_account(db, resB.session, account_ref="ACC1", admin=admin, ttl_minutes=15)
    assert e.value.code == "account_capacity"


# ═══ Phase 3: deposit integrity ═══════════════════════════════════════════════════════════════════
@pytest.mark.asyncio
async def test_replacement_does_not_duplicate_deposit(db):
    merchant = await _merchant(db); admin = await _admin(db)
    await _account(db, "ACC1"); await _account(db, "ACC2")
    gen = await _generate(db, merchant, admin, account_ref="ACC1")
    await svc.replace(db, gen.session, account_ref="ACC2", admin=admin, reason="x", ttl_minutes=15)
    # Two sessions, but still exactly ONE deposit transaction.
    txs = (await db.execute(select(Transaction).where(Transaction.type == TxType.DEPOSIT_REQUEST))).scalars().all()
    assert len(txs) == 1
    sessions = (await db.execute(select(SecurePaymentSession))).scalars().all()
    assert len(sessions) == 2


def test_accounting_status_semantics():
    """Approved secure deposits count toward completed totals; rejected ones never do."""
    assert TxStatus.DEPOSITED in txr._COMPLETED_STATUSES
    assert TxStatus.REJECTED not in txr._COMPLETED_STATUSES


@pytest.mark.asyncio
async def test_normal_deposit_still_works(db):
    from app.schemas.schemas import DepositCreate
    merchant = await _merchant(db)
    await _account(db)
    out = await txr.create_deposit(
        DepositCreate(amount=1000.0, depositType="UPI", memberName="M", memberId="MBR9",
                      accountType="Current Account", accountNumber="123", ifsc="HDFC0001234",
                      bankName="HDFC Bank", accountHolder="M"),
        db, merchant)
    assert out["type"] == TxType.DEPOSIT_REQUEST
    assert (await db.execute(select(SecurePaymentSession))).scalars().first() is None
