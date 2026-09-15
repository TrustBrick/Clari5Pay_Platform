"""Tests for retiring "Bank Transfer" as a deposit type for NEW requests — Production port.

Bank Transfer (deposit_type='BANK') is no longer offered on the deposit form, and the server
refuses it too, so the rule holds against a request made outside the UI. What must be true:

  1. **A new Bank Transfer request is refused**, however the type is spelled, and a refused request
     leaves nothing behind — no transaction and no saved account.
  2. **Historical Bank Transfer deposits stay fully supported.** They open, read back exactly as
     stored, and one still in flight can still be sent an account, take its slip and be completed.
     Nothing about them is modified.
  3. **Every other deposit type is untouched** — UPI, IMPS, NEFT, RTGS, Cash, Crypto, Card and CDM
     each still create and land in the state they always have.
  4. **Only deposit CREATION checks it.** Withdrawals are not involved.

NO PRODUCTION REFERENCE IDS ARE CONSUMED — ``_next_ref`` is patched to a counter.

Run from the backend directory:

    python -m pytest tests/test_bank_transfer_retired.py -v
"""
from __future__ import annotations

import inspect
from datetime import date, datetime

import pytest
import pytest_asyncio
from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.api.routes import transactions as txr
from app.db.session import Base
from app.models.models import (
    AccountMaster, AccountType, MerchantBankAccount, Transaction, TxStatus, TxType, User, UserRole,
)
from app.schemas.schemas import AccountSubmitRequest, DepositCreate, SlipRequest

PROOF = "data:image/png;base64,iVBORw0KGgo="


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
        return str(counter["n"])

    monkeypatch.setattr(txr, "_next_ref", fake_next_ref)
    return counter


async def _merchant(db: AsyncSession, uid: int = 7, role: str = "DATA_OPERATOR") -> User:
    user = User(id=uid, username=f"op{uid}", name="BELLAGIO", role=UserRole.MERCHANT,
                hashed_password="x", email=f"op{uid}@test.local", merchant_role=role, pay_in="DEP")
    db.add(user)
    await db.flush()
    return user


def _admin() -> User:
    return User(id=1, username="admin1", name="Admin One", role=UserRole.ADMIN)


async def _account(db: AsyncSession, ref: str = "ACC1") -> AccountMaster:
    acc = AccountMaster(
        reference_number=ref, account_name="Account A", account_number=f"AC{ref}",
        ifsc_code="HDFC0001234", bank_name="HDFC Bank", branch="Mumbai",
        account_type=AccountType.CURRENT, status="ACTIVE", created_date=date.today(),
        created_time="10:00:00", highest_credit=500000.0, highest_debit=50000.0,
    )
    db.add(acc)
    await db.flush()
    return acc


def _bank_payload(deposit_type: str, **kw) -> DepositCreate:
    base = dict(amount=45000.0, depositType=deposit_type, memberName="Test Member", memberId="MBR1",
                accountHolder="Test Member", accountNumber="999", ifsc="HDFC0001234",
                bankName="HDFC Bank", saveBankAccount=True)
    base.update(kw)
    return DepositCreate(**base)


async def _count(db: AsyncSession, model) -> int:
    return (await db.execute(select(func.count()).select_from(model))).scalar()


async def _historical_bank(db: AsyncSession, *, ref: str, status: TxStatus,
                           admin_ref: str | None) -> Transaction:
    tx = Transaction(
        ref=ref, type=TxType.DEPOSIT_REQUEST, amount=25000.0, status=status, merchant_id=7,
        merchant_name="BELLAGIO", tx_date=date.today(), tx_time="10:00:00", deposit_type="BANK",
        member_id="MBR9", member_name="Old Member", admin_ref=admin_ref, utr="UTR123",
        admin_bank_details="Account Name: Account A\nBank: HDFC Bank" if admin_ref else None,
        created_at=datetime(2026, 8, 1, 4, 30),
    )
    db.add(tx)
    await db.flush()
    return tx


async def _raw(db: AsyncSession, tx_id: int) -> dict:
    """Every column of one transaction, deferred image columns included."""
    table = Transaction.__table__
    return dict((await db.execute(select(table).where(table.c.id == tx_id))).mappings().one())


# ── 1. A new Bank Transfer request is rejected ─────────────────────────────────────────────────

@pytest.mark.asyncio
@pytest.mark.parametrize("spelling", ["BANK", "bank", " Bank ", "Bank Transfer", "BANK_TRANSFER", "bank-transfer"])
async def test_a_new_bank_transfer_request_is_rejected_and_leaves_nothing_behind(db, spelling):
    merchant = await _merchant(db)
    with pytest.raises(HTTPException) as e:
        await txr.create_deposit(_bank_payload(spelling), db, merchant)
    assert e.value.status_code == 400
    assert "Bank Transfer is no longer available" in e.value.detail
    assert await _count(db, Transaction) == 0
    assert await _count(db, MerchantBankAccount) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["DATA_OPERATOR", "DEO", "DEPOSIT_OPERATOR"])
async def test_no_deposit_creating_role_can_raise_a_bank_transfer(db, role):
    merchant = await _merchant(db, role=role)
    with pytest.raises(HTTPException) as e:
        await txr.create_deposit(_bank_payload("BANK"), db, merchant)
    assert e.value.status_code == 400


# ── 2. Historical Bank Transfer deposits remain fully supported ────────────────────────────────

@pytest.mark.asyncio
async def test_a_historical_bank_transfer_deposit_can_still_be_viewed_unchanged(db):
    merchant = await _merchant(db)
    tx = await _historical_bank(db, ref="DEP_OLD", status=TxStatus.DEPOSITED, admin_ref="ACC1")
    before = await _raw(db, tx.id)

    by_owner = await txr.get_transaction_detail(f"TXN{tx.id:03d}", db, merchant)
    by_admin = await txr.get_transaction_detail(f"TXN{tx.id:03d}", db, _admin())

    for payload in (by_owner, by_admin):
        assert payload["ref"] == "DEP_OLD"
        assert payload["depositType"] == "BANK"
        assert payload["status"] == TxStatus.DEPOSITED
        assert payload["adminRef"] == "ACC1"
        assert payload["adminBankDetails"] == tx.admin_bank_details
        assert payload["cdmVerification"] is None
    assert await _raw(db, tx.id) == before


@pytest.mark.asyncio
async def test_a_new_rejection_does_not_touch_existing_bank_transfer_rows(db):
    merchant = await _merchant(db)
    tx = await _historical_bank(db, ref="DEP_OLD", status=TxStatus.ACCOUNT_SUBMITTED, admin_ref="ACC1")
    before = await _raw(db, tx.id)
    with pytest.raises(HTTPException):
        await txr.create_deposit(_bank_payload("BANK"), db, merchant)
    assert await _count(db, Transaction) == 1
    assert await _raw(db, tx.id) == before


@pytest.mark.asyncio
async def test_an_in_flight_historical_bank_transfer_still_completes_its_workflow(db):
    """Raised before the retirement and still open: Admin sends the account, merchant submits the
    slip, Admin marks it deposited — the ordinary path, with no Bank Transfer check in the way."""
    merchant = await _merchant(db)
    await _account(db)
    tx = await _historical_bank(db, ref="DEP_WAIT", status=TxStatus.ACCOUNT_REQUESTED, admin_ref=None)
    tx_id = f"TXN{tx.id:03d}"

    sent = await txr.account_submit(tx_id, AccountSubmitRequest(adminRef="ACC1", adminBankDetails="Account: ACC1"), db, _admin())
    assert sent["status"] == TxStatus.ACCOUNT_SUBMITTED and sent["depositType"] == "BANK"
    slip = await txr.submit_slip(tx_id, SlipRequest(merchantProofs=[PROOF], merchantRef="UTR9"), None, db, merchant)
    assert slip["status"] == TxStatus.SUPERVISOR_REVIEW
    row = await txr._get_tx(tx_id, db)
    row.status = TxStatus.SLIP_SUBMITTED
    await db.flush()
    done = await txr.mark_done(tx_id, None, None, db, _admin())
    assert done["status"] == TxStatus.DEPOSITED and done["depositType"] == "BANK"


# ── 3. Every other deposit type continues to work ──────────────────────────────────────────────

@pytest.mark.asyncio
@pytest.mark.parametrize("dtype", ["IMPS", "NEFT", "RTGS"])
async def test_bank_rails_still_create(db, dtype):
    merchant = await _merchant(db)
    out = await txr.create_deposit(_bank_payload(dtype), db, merchant)
    assert out["status"] == TxStatus.ACCOUNT_REQUESTED and out["depositType"] == dtype


@pytest.mark.asyncio
async def test_upi_still_creates(db):
    merchant = await _merchant(db)
    out = await txr.create_deposit(_bank_payload("UPI", senderUpiId="member@ybl"), db, merchant)
    assert out["status"] == TxStatus.ACCOUNT_REQUESTED and out["depositType"] == "UPI"


@pytest.mark.asyncio
async def test_cash_still_creates_straight_into_review(db):
    merchant = await _merchant(db)
    out = await txr.create_deposit(DepositCreate(
        amount=1000.0, depositType="CASH", memberName="M", memberId="MBR3",
        depositDetails={"village": "V", "city": "C", "mobile": "9"}, proofs=[PROOF]), db, merchant)
    assert out["status"] == TxStatus.SLIP_SUBMITTED and out["depositType"] == "CASH"


@pytest.mark.asyncio
async def test_crypto_still_creates_straight_into_review(db):
    merchant = await _merchant(db)
    out = await txr.create_deposit(DepositCreate(
        amount=1000.0, depositType="CRYPTO", memberName="M", memberId="MBR4",
        depositDetails={"walletAddress": "TXYZ", "network": "TRC20", "txHash": "0xabc"},
        proofs=[PROOF]), db, merchant)
    assert out["status"] == TxStatus.SLIP_SUBMITTED and out["depositType"] == "CRYPTO"


@pytest.mark.asyncio
async def test_card_still_creates_and_waits_for_the_payment_link(db):
    merchant = await _merchant(db, role="DEO")
    out = await txr.create_deposit(_bank_payload("CARD"), db, merchant)
    assert out["status"] == TxStatus.ACCOUNT_REQUESTED and out["depositType"] == "CARD"


@pytest.mark.asyncio
async def test_cdm_still_creates_and_waits_for_the_admin(db):
    merchant = await _merchant(db)
    out = await txr.create_deposit(DepositCreate(
        amount=50000.0, depositType="CDM", memberName="M", memberId="MBR5"), db, merchant)
    assert out["status"] == TxStatus.ACCOUNT_REQUESTED and out["depositType"] == "CDM"


# ── 4. Only deposit creation checks it ─────────────────────────────────────────────────────────

def test_only_deposit_creation_applies_the_rule():
    assert "_is_retired_new_deposit_type" in inspect.getsource(txr.create_deposit)
    for fn in (txr.create_withdrawal, txr.account_submit, txr.submit_slip, txr.mark_done,
               txr.get_transaction_detail):
        assert "_is_retired_new_deposit_type" not in inspect.getsource(fn), fn.__name__
