"""Secure Payment Links — the player-facing bank-detail distribution feature (production port).

A secure link is not a deposit type: it is how the receiving account of an ordinary Bank/UPI
deposit is handed to the player once an Admin assigns an account. These tests pin the properties
the feature promises, scoped to what this production port actually ships:

* **Off by default.** With SECURE_LINKS_ENABLED false, assigning an account changes nothing — no
  link, no redaction, the pre-existing flow untouched.
* **Only UPI/IMPS/NEFT/RTGS/BANK deposits are eligible.** CDM (and every other type) keeps its
  existing flow even with the feature on.
* **Merchant redaction is permanent and keyed off delivery, not link state.** Once a deposit's
  account was ever delivered by secure link, a non-admin viewer never sees the receiving account
  or the Admin's verification fields — including after the link expires, is revoked, or the
  deposit is rejected/cancelled.
* **The Admin cannot complete a secure deposit ahead of the player.** `/done` requires submitted
  proof; rejecting or cancelling before that proof closes the link/session instead of leaving it
  live.
"""
from __future__ import annotations

from datetime import date

import pytest
import pytest_asyncio
from cryptography.fernet import Fernet
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.db.session import Base

from app.api.routes import transactions as txr
from app.core import config
from app.models.models import (
    AccountMaster, AccountType, Notification, SecurePaymentSession, Transaction, TxStatus,
    User, UserRole,
)
from app.schemas.schemas import (
    AccountSubmitRequest, DepositCreate, ReasonRequest, RejectRequest, SecureRevoke,
)
from app.services import secure_payments as securepay

PROOF = "data:image/png;base64,cmVjZWlwdA=="


class _Req:
    client = None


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
    """No production reference number is drawn, and no Redis connection is attempted."""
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
    """Turn the feature on with a usable key/base-url for the duration of one test."""
    monkeypatch.setattr(config.settings, "SECURE_LINKS_ENABLED", True)
    monkeypatch.setattr(config.settings, "SECURE_LINK_ENC_KEY", Fernet.generate_key().decode())
    monkeypatch.setattr(config.settings, "SECURE_LINK_BASE_URL", "https://pay.example.com")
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


async def _account(db: AsyncSession, ref: str = "ACC1") -> AccountMaster:
    acc = AccountMaster(
        reference_number=ref, account_name="sindu", account_number=f"AC{ref}",
        ifsc_code="HDFC0001234", bank_name="HDFC Bank", branch="Mumbai",
        account_type=AccountType.CURRENT, status="ACTIVE", created_date=date.today(),
        created_time="10:00:00", highest_credit=900000.0, highest_debit=50000.0,
        cdm_daily_limit=100000.0,
    )
    db.add(acc)
    await db.flush()
    return acc


def _upi_payload(amount: float = 10000.0, member: str = "MBR1") -> DepositCreate:
    return DepositCreate(amount=amount, depositType="UPI", memberName="Test Member", memberId=member)


def _cdm_payload(amount: float = 10000.0, member: str = "MBR1") -> DepositCreate:
    return DepositCreate(amount=amount, depositType="CDM", memberName="Test Member", memberId=member)


async def _assign(db, tx_id: str, ref: str = "ACC1", actor: User | None = None) -> dict:
    return await txr.account_submit(
        tx_id, AccountSubmitRequest(adminRef=ref, adminBankDetails="Test Bank Details"),
        db, actor or _admin())


def _raw_token_from(link: str) -> str:
    return link.split("#", 1)[1]


async def _newest_session(db, tx_id: int):
    return await securepay.newest_session(db, tx_id)


# ═══ Off by default ═════════════════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_disabled_by_default_assignment_is_unaffected(db, links_disabled):
    merchant = await _merchant(db)
    await _account(db)
    out = await txr.create_deposit(_upi_payload(), db, merchant)

    sent = await _assign(db, out["id"])

    assert sent["status"] == TxStatus.ACCOUNT_SUBMITTED
    assert sent["secureDelivery"] is False
    assert sent["secureLink"] is None
    assert sent["adminRef"] == "ACC1", "fields are not hidden when the deposit was never secure"
    tx = await txr._get_tx(out["id"], db)
    assert tx.secure_delivery_at is None
    assert (await _newest_session(db, tx.id)) is None


# ═══ Eligibility ═════════════════════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_eligible_upi_deposit_gets_a_secure_link_on_account_submit(db, links_enabled):
    merchant = await _merchant(db)
    await _account(db)
    out = await txr.create_deposit(_upi_payload(), db, merchant)

    sent = await _assign(db, out["id"])

    assert sent["status"] == TxStatus.ACCOUNT_SUBMITTED
    assert sent["secureDelivery"] is True
    assert sent["secureStatus"] == securepay.ACTIVE
    assert sent["secureLink"] and sent["secureLink"].startswith("https://pay.example.com/pay#")
    tx = await txr._get_tx(out["id"], db)
    assert tx.secure_delivery_at is not None
    session = await _newest_session(db, tx.id)
    assert session is not None and session.status == securepay.ACTIVE
    assert session.account_ref == "ACC1"


@pytest.mark.asyncio
async def test_cdm_deposit_is_never_secure_even_with_links_enabled(db, links_enabled):
    merchant = await _merchant(db)
    await _account(db)
    out = await txr.create_deposit(_cdm_payload(), db, merchant)

    sent = await _assign(db, out["id"])

    assert sent["secureDelivery"] is False
    assert sent["secureLink"] is None
    tx = await txr._get_tx(out["id"], db)
    assert tx.secure_delivery_at is None
    assert (await _newest_session(db, tx.id)) is None


@pytest.mark.asyncio
async def test_repeated_send_of_the_same_account_reuses_the_live_link(db, links_enabled):
    merchant = await _merchant(db)
    await _account(db)
    out = await txr.create_deposit(_upi_payload(), db, merchant)
    first = await _assign(db, out["id"])

    second = await _assign(db, out["id"])

    assert second["secureLink"] == first["secureLink"]
    rows = (await db.execute(select(SecurePaymentSession))).scalars().all()
    assert len(rows) == 1, "a retried assignment to the same account must not mint a second link"


# ═══ Merchant redaction vs admin view ═══════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_merchant_view_hides_admin_fields_but_keeps_the_link(db, links_enabled):
    merchant = await _merchant(db)
    await _account(db)
    out = await txr.create_deposit(_upi_payload(), db, merchant)
    await _assign(db, out["id"])

    merchant_view = await txr.get_transaction_detail(out["id"], db, merchant)
    admin_view = await txr.get_transaction_detail(out["id"], db, _admin())

    for field in ("adminRef", "adminBankDetails", "adminUpiId", "adminBankImage", "adminProof",
                 "processedBy", "approvedBy"):
        assert merchant_view[field] is None, f"{field} must be hidden from the merchant"
    assert merchant_view["secureStatus"] == securepay.ACTIVE
    assert merchant_view["secureLink"], "the owning merchant still needs the link to share it"

    assert admin_view["adminRef"] == "ACC1", "the admin keeps full detail"


@pytest.mark.asyncio
async def test_redaction_survives_link_revocation(db, links_enabled):
    merchant = await _merchant(db)
    await _account(db)
    out = await txr.create_deposit(_upi_payload(), db, merchant)
    await _assign(db, out["id"])
    tx = await txr._get_tx(out["id"], db)
    await securepay.lock_tx(db, tx)
    tx = await txr._get_tx(out["id"], db)
    await securepay.revoke(db, tx, by="Priya Nair", reason="test")
    await db.flush()

    merchant_view = await txr.get_transaction_detail(out["id"], db, merchant)

    assert merchant_view["adminRef"] is None, "redaction is permanent, not tied to link state"
    assert merchant_view["secureStatus"] == securepay.REVOKED


# ═══ /done requires the player's proof ══════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_mark_done_is_refused_before_the_player_submits_proof(db, links_enabled):
    merchant = await _merchant(db)
    await _account(db)
    out = await txr.create_deposit(_upi_payload(), db, merchant)
    await _assign(db, out["id"])

    with pytest.raises(HTTPException) as e:
        await txr.mark_done(out["id"], None, None, db, _admin())

    assert e.value.status_code == 409
    tx = await txr._get_tx(out["id"], db)
    assert tx.status == TxStatus.ACCOUNT_SUBMITTED, "nothing changed on the refused attempt"


@pytest.mark.asyncio
async def test_mark_done_succeeds_once_the_player_has_submitted_proof(db, links_enabled):
    merchant = await _merchant(db)
    await _account(db)
    out = await txr.create_deposit(_upi_payload(), db, merchant)
    sent = await _assign(db, out["id"])
    raw_token = _raw_token_from(sent["secureLink"])

    activation = await securepay.activate(
        db, raw_token=raw_token, device_cookie=None, ip="1.2.3.4", user_agent="pytest")
    await securepay.submit_proof(
        db, raw_token=raw_token, device_cookie=activation.device_secret,
        csrf_header=activation.csrf_token, utr="UTR1234567", proof_values=[PROOF])
    await db.flush()
    tx = await txr._get_tx(out["id"], db)
    assert tx.status == TxStatus.SLIP_SUBMITTED

    done = await txr.mark_done(out["id"], None, None, db, _admin())

    assert done["status"] == TxStatus.DEPOSITED
    session = await _newest_session(db, tx.id)
    assert session.status == securepay.COMPLETED


# ═══ Rejection / flag-risk / cancellation close the link ════════════════════════════════════════

@pytest.mark.asyncio
async def test_reject_before_proof_revokes_the_live_link_and_hides_the_reason(db, links_enabled):
    merchant = await _merchant(db)
    await _account(db)
    out = await txr.create_deposit(_upi_payload(), db, merchant)
    sent = await _assign(db, out["id"])

    await txr.reject_transaction(
        out["id"], RejectRequest(reason="payment not received"), None, db, _admin())

    tx = await txr._get_tx(out["id"], db)
    assert tx.status == TxStatus.REJECTED
    session = await _newest_session(db, tx.id)
    assert session.status == securepay.REVOKED
    note = (await db.execute(
        select(Notification).where(Notification.user_id == tx.merchant_id)
    )).scalars().all()[-1]
    assert note.message == f"{tx.ref} rejected", "the merchant is never shown the admin's reason"


@pytest.mark.asyncio
async def test_flag_high_risk_closes_the_secure_session(db, links_enabled):
    merchant = await _merchant(db)
    await _account(db)
    out = await txr.create_deposit(_upi_payload(), db, merchant)
    await _assign(db, out["id"])

    await txr.flag_high_risk(out["id"], ReasonRequest(reason="no credit seen"), db, _admin())

    tx = await txr._get_tx(out["id"], db)
    assert tx.status == TxStatus.REJECTED and tx.high_risk is True
    session = await _newest_session(db, tx.id)
    assert session.status == securepay.REVOKED


@pytest.mark.asyncio
async def test_merchant_cancel_before_proof_revokes_the_link(db, links_enabled):
    merchant = await _merchant(db)
    await _account(db)
    out = await txr.create_deposit(_upi_payload(), db, merchant)
    await _assign(db, out["id"])

    cancelled = await txr.cancel_transaction(
        out["id"], ReasonRequest(reason="raised by mistake"), db, merchant)

    assert cancelled["status"] == TxStatus.CANCELLED
    tx = await txr._get_tx(out["id"], db)
    session = await _newest_session(db, tx.id)
    assert session.status == securepay.REVOKED


@pytest.mark.asyncio
async def test_merchant_cancel_is_refused_once_proof_is_submitted(db, links_enabled):
    merchant = await _merchant(db)
    await _account(db)
    out = await txr.create_deposit(_upi_payload(), db, merchant)
    sent = await _assign(db, out["id"])
    raw_token = _raw_token_from(sent["secureLink"])
    activation = await securepay.activate(
        db, raw_token=raw_token, device_cookie=None, ip=None, user_agent=None)
    await securepay.submit_proof(
        db, raw_token=raw_token, device_cookie=activation.device_secret,
        csrf_header=activation.csrf_token, utr="UTR1234567", proof_values=[PROOF])
    await db.flush()

    with pytest.raises(HTTPException) as e:
        await txr.cancel_transaction(
            out["id"], ReasonRequest(reason="too late"), db, merchant)

    assert e.value.status_code == 409
    tx = await txr._get_tx(out["id"], db)
    assert tx.status == TxStatus.SLIP_SUBMITTED, "the deposit is untouched by the refused cancel"


# ═══ The admin secure-link panel ════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_get_and_revoke_secure_link_endpoints(db, links_enabled):
    merchant = await _merchant(db)
    await _account(db)
    out = await txr.create_deposit(_upi_payload(), db, merchant)
    await _assign(db, out["id"])

    record = await txr.get_secure_link(out["id"], db, _admin())
    assert record["status"] == securepay.ACTIVE and record["canRevoke"] is True

    revoked = await txr.revoke_secure_link(
        out["id"], SecureRevoke(reason="reissuing"), None, db, _admin())

    assert revoked["status"] == securepay.REVOKED and revoked["canRevoke"] is False
    tx = await txr._get_tx(out["id"], db)
    assert tx.status == TxStatus.ACCOUNT_SUBMITTED, "revoking the link does not change the deposit"


@pytest.mark.asyncio
async def test_revoke_secure_link_refused_for_a_non_secure_deposit(db, links_disabled):
    merchant = await _merchant(db)
    await _account(db)
    out = await txr.create_deposit(_upi_payload(), db, merchant)
    await _assign(db, out["id"])

    with pytest.raises(HTTPException) as e:
        await txr.revoke_secure_link(
            out["id"], SecureRevoke(reason="n/a"), None, db, _admin())

    assert e.value.status_code == 404
