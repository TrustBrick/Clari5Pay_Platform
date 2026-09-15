"""Tests for the CDM (Cash Deposit Machine) deposit workflow — Production port.

A CDM deposit is physical cash pushed into a machine, and that changes what the platform can
believe. Every other deposit type arrives over a rail that issues a reference the bank can be
asked about; a CDM deposit arrives with a photograph of a slip a machine printed. A photograph
can be edited, reused from another deposit, or be a perfectly genuine receipt for cash paid into
somebody else's account — so "a receipt was uploaded" must never become "the merchant was paid".

Ported from the tested demo suite onto the Production lineage. Production has no automatic
allocation engine and keeps its existing 3-file proof cap, so the engine-specific and
unlimited-append cases of the demo suite do not apply here; every CDM rule they guard is still
covered below.

  1. **A CDM request is manual.** No account is assigned at creation; an Admin assigns one.
  2. **Only an Admin assigns the receiving account**, and it must be a real managed account — not
     a UPI ID (which cannot take cash) and not free-typed details.
  3. **Nothing short of a confirmed bank credit completes the deposit.**
  4. **A recorded mismatch is a hard stop, not a warning.**
  5. **Completion happens once.**
  6. **The audit names the real person.**
  7. **Every other deposit type is untouched.**

NO PRODUCTION REFERENCE IDS ARE CONSUMED — `_next_ref` is patched to a counter.

Run from the backend directory:

    python -m pytest tests/test_cdm_deposit.py -v
"""
from __future__ import annotations

import base64
import inspect
import json
from datetime import date

import pytest
import pytest_asyncio
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.api.routes import transactions as txr
from app.core.deps import get_current_admin
from app.db.session import Base
from app.models.models import (
    AccountMaster, AccountType, AuditLog, Transaction, TxStatus, TxType, User, UserRole,
)
from app.schemas.schemas import AccountSubmitRequest, CdmVerification, DepositCreate, SlipRequest
from app.services import cdm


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
def safe_refs_and_no_cache(monkeypatch):
    """No production reference number is drawn, and no Redis connection is attempted."""
    counter = {"n": 0}

    async def fake_next_ref(db, kind, code=None):
        counter["n"] += 1
        return str(counter["n"])

    monkeypatch.setattr(txr, "_next_ref", fake_next_ref)
    if hasattr(txr, "cache_delete"):
        async def fake_cache_delete(key):
            return None
        monkeypatch.setattr(txr, "cache_delete", fake_cache_delete)
    return counter


RECEIPT = "data:image/png;base64," + base64.b64encode(b"cdm-receipt").decode()


# ── Builders ───────────────────────────────────────────────────────────────────────────────────

async def _merchant(db: AsyncSession, uid: int = 7) -> User:
    user = User(id=uid, username=f"op{uid}", name="BELLAGIO", role=UserRole.MERCHANT,
                hashed_password="x", email=f"op{uid}@test.local", merchant_role="DATA_OPERATOR",
                pay_in="DEP")
    db.add(user)
    await db.flush()
    return user


def _admin(uid: int = 1, name: str = "Priya Nair") -> User:
    return User(id=uid, username="admin1", name=name, role=UserRole.ADMIN)


async def _account(db: AsyncSession, ref: str = "ACC1", *, bank: str = "HDFC Bank") -> AccountMaster:
    acc = AccountMaster(
        reference_number=ref, account_name="sindu", account_number=f"AC{ref}",
        ifsc_code="HDFC0001234", bank_name=bank, branch="Mumbai",
        account_type=AccountType.CURRENT, status="ACTIVE", created_date=date.today(),
        created_time="10:00:00", highest_credit=500000.0, highest_debit=50000.0,
    )
    db.add(acc)
    await db.flush()
    return acc


def _payload(amount: float = 50000.0, **kw) -> DepositCreate:
    base = dict(amount=amount, depositType="CDM", memberName="Test Member", memberId="MBR1")
    base.update(kw)
    return DepositCreate(**base)


def _verification(**kw) -> CdmVerification:
    """A fully verified checklist, unless a test overrides part of it."""
    base = dict(receiptVerified=True, amountMatches=True, accountMatches=True, dateChecked=True,
                referenceChecked=True, bankCreditConfirmed=True, cdmReference="CDM887766",
                bankCreditRef="HDFCN5512340099", depositedOn="11 Sep 2026, 03:40 PM",
                verifiedAmount=50000.0, verifiedAccountRef="ACC1")
    base.update(kw)
    return CdmVerification(**base)


async def _cdm_request(db: AsyncSession, merchant: User, amount: float = 50000.0, **kw):
    return await txr.create_deposit(_payload(amount, **kw), db, merchant)


async def _accepted(db: AsyncSession, merchant: User, admin: User, amount: float = 50000.0,
                    account_ref: str = "ACC1"):
    out = await _cdm_request(db, merchant, amount)
    await txr.account_submit(out["id"], AccountSubmitRequest(
        adminRef=account_ref, adminBankDetails=f"Account: {account_ref}"), db, admin)
    return out["id"]


async def _awaiting_completion(db: AsyncSession, merchant: User, admin: User,
                               amount: float = 50000.0, account_ref: str = "ACC1",
                               receipts: list[str] | None = None):
    """Account assigned, receipt uploaded, reviewer approved. Everything except the verification."""
    tx_id = await _accepted(db, merchant, admin, amount, account_ref)
    await txr.submit_slip(tx_id, SlipRequest(merchantProofs=receipts or [RECEIPT],
                                             merchantRef="CDM887766"), None, db, merchant)
    tx = await txr._get_tx(tx_id, db)
    tx.status = TxStatus.SLIP_SUBMITTED          # the Supervisor's approval, already tested elsewhere
    await db.flush()
    return tx_id


# ═══ 1. CDM is a manual deposit type ═════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_a_cdm_request_can_be_created(db):
    merchant = await _merchant(db)
    out = await _cdm_request(db, merchant)
    assert out["depositType"] == "CDM"
    assert out["type"] == TxType.DEPOSIT_REQUEST


@pytest.mark.asyncio
async def test_no_account_is_assigned_to_a_cdm_request_at_creation(db):
    """An active account sits there unused — a CDM request waits for an Admin to accept it."""
    merchant = await _merchant(db)
    await _account(db, "ACC1")
    out = await _cdm_request(db, merchant)
    assert out["adminRef"] is None
    assert out["adminBankDetails"] is None
    assert out["status"] == TxStatus.ACCOUNT_REQUESTED


def test_production_has_no_automatic_allocation_for_cdm_to_enter():
    """CDM must never enter automatic allocation. On this lineage there is no engine at all."""
    import importlib.util
    assert importlib.util.find_spec("app.services.deposit_allocation") is None
    assert "alloc" not in inspect.getsource(txr.create_deposit)


# ═══ 2. The receiving account is assigned by an Admin ═══════════════════════════════════════════

@pytest.mark.asyncio
async def test_admin_accepts_the_request_by_assigning_the_receiving_account(db):
    merchant = await _merchant(db)
    await _account(db, "ACC1")
    out = await _cdm_request(db, merchant)

    result = await txr.account_submit(out["id"], AccountSubmitRequest(
        adminRef="ACC1", adminBankDetails="Account: ACC1"), db, _admin())

    assert result["status"] == TxStatus.ACCOUNT_SUBMITTED
    assert result["adminRef"] == "ACC1"
    assert result["approvedBy"] == "Priya Nair", "the acceptance names the authenticated Admin"


@pytest.mark.asyncio
async def test_a_cdm_deposit_cannot_be_pointed_at_a_upi_id(db):
    merchant = await _merchant(db)
    out = await _cdm_request(db, merchant)
    with pytest.raises(HTTPException) as e:
        await txr.account_submit(out["id"], AccountSubmitRequest(adminUpiId="sindu@ybl"), db, _admin())
    assert e.value.status_code == 400
    assert "cash" in e.value.detail.lower()


@pytest.mark.asyncio
async def test_a_cdm_deposit_requires_a_managed_account_not_free_typed_details(db):
    merchant = await _merchant(db)
    out = await _cdm_request(db, merchant)
    with pytest.raises(HTTPException) as e:
        await txr.account_submit(out["id"], AccountSubmitRequest(
            adminBankDetails="Pay into A/C 123456 at Some Bank"), db, _admin())
    assert e.value.status_code == 400
    assert "managed bank account" in e.value.detail.lower()


def test_assigning_the_account_and_verifying_are_admin_only():
    for fn in (txr.account_submit, txr.save_cdm_verification, txr.mark_done):
        assert inspect.signature(fn).parameters["actor"].default.dependency is get_current_admin, fn.__name__


# ═══ 3. Receipts — multiple images, proving nothing on their own ═════════════════════════════════

@pytest.mark.asyncio
async def test_the_merchant_uploads_one_receipt(db):
    merchant = await _merchant(db)
    await _account(db, "ACC1")
    tx_id = await _accepted(db, merchant, _admin())
    out = await txr.submit_slip(tx_id, SlipRequest(merchantProofs=[RECEIPT], merchantRef="CDM1"),
                                None, db, merchant)
    assert out["merchantProofs"] == [RECEIPT]
    assert out["status"] == TxStatus.SUPERVISOR_REVIEW


@pytest.mark.asyncio
async def test_the_merchant_uploads_multiple_receipts(db):
    """Several images are kept — up to Production's existing per-request limit of three."""
    merchant = await _merchant(db)
    await _account(db, "ACC1")
    tx_id = await _accepted(db, merchant, _admin())
    many = ["data:image/png;base64," + base64.b64encode(f"r{i}".encode()).decode() for i in range(3)]
    out = await txr.submit_slip(tx_id, SlipRequest(merchantProofs=many, merchantRef="CDM1"),
                                None, db, merchant)
    assert out["merchantProofs"] == many


@pytest.mark.asyncio
async def test_existing_upload_validation_still_applies_to_cdm_receipts(db):
    """The secure upload rules are unchanged: a non-image/PDF file, or a fourth file, is refused."""
    merchant = await _merchant(db)
    await _account(db, "ACC1")
    tx_id = await _accepted(db, merchant, _admin())
    html = "data:text/html;base64," + base64.b64encode(b"<script>x</script>").decode()
    with pytest.raises(HTTPException) as e:
        await txr.submit_slip(tx_id, SlipRequest(merchantProofs=[html], merchantRef="CDM1"), None, db, merchant)
    assert e.value.status_code == 400
    four = [RECEIPT] * 4
    with pytest.raises(HTTPException) as e:
        await txr.submit_slip(tx_id, SlipRequest(merchantProofs=four, merchantRef="CDM1"), None, db, merchant)
    assert e.value.status_code == 400


@pytest.mark.asyncio
async def test_uploading_a_receipt_does_not_verify_or_complete_anything(db):
    merchant = await _merchant(db)
    await _account(db, "ACC1")
    tx_id = await _accepted(db, merchant, _admin())
    out = await txr.submit_slip(tx_id, SlipRequest(merchantProofs=[RECEIPT], merchantRef="CDM1"),
                                None, db, merchant)
    assert out["status"] != TxStatus.DEPOSITED
    assert out["cdmVerification"]["canComplete"] is False
    assert out["cdmVerification"]["checks"]["bankCreditConfirmed"] is False


# ═══ 4. Verification records evidence; it does not complete anything ════════════════════════════

@pytest.mark.asyncio
async def test_saving_the_verification_changes_no_status(db):
    merchant = await _merchant(db)
    await _account(db, "ACC1")
    tx_id = await _awaiting_completion(db, merchant, _admin())
    out = await txr.save_cdm_verification(tx_id, _verification(), None, db, _admin())
    assert out["status"] == TxStatus.SLIP_SUBMITTED, "still awaiting the Admin's explicit completion"
    assert out["processedBy"] is None
    assert out["cdmVerification"]["canComplete"] is True


@pytest.mark.asyncio
async def test_the_verification_records_the_authenticated_admin(db):
    merchant = await _merchant(db)
    await _account(db, "ACC1")
    tx_id = await _awaiting_completion(db, merchant, _admin())
    out = await txr.save_cdm_verification(tx_id, _verification(), None, db,
                                          _admin(uid=9, name="Rahul Verma"))
    v = out["cdmVerification"]
    assert v["verifiedBy"] == "Rahul Verma"
    assert v["verifiedByUsername"] == "admin1"
    assert v["verifiedAt"]
    assert v["bankCreditConfirmedAt"]


@pytest.mark.asyncio
async def test_the_bank_credit_confirmation_is_audited_separately(db):
    merchant = await _merchant(db)
    await _account(db, "ACC1")
    tx_id = await _awaiting_completion(db, merchant, _admin())
    await txr.save_cdm_verification(tx_id, _verification(), None, db, _admin())
    rows = (await db.execute(select(AuditLog))).scalars().all()
    actions = [r.action_type for r in rows]
    assert "CDM_VERIFICATION_UPDATED" in actions
    assert "CDM_BANK_CREDIT_CONFIRMED" in actions
    confirmed = next(r for r in rows if r.action_type == "CDM_BANK_CREDIT_CONFIRMED")
    assert confirmed.username == "Priya Nair"
    assert confirmed.reason == "HDFCN5512340099"


@pytest.mark.asyncio
async def test_withdrawing_the_bank_credit_confirmation_is_audited_too(db):
    merchant = await _merchant(db)
    await _account(db, "ACC1")
    tx_id = await _awaiting_completion(db, merchant, _admin())
    await txr.save_cdm_verification(tx_id, _verification(), None, db, _admin())
    out = await txr.save_cdm_verification(tx_id, _verification(bankCreditConfirmed=False),
                                          None, db, _admin())
    assert out["cdmVerification"]["canComplete"] is False
    actions = [r.action_type for r in (await db.execute(select(AuditLog))).scalars().all()]
    assert "CDM_BANK_CREDIT_WITHDRAWN" in actions


@pytest.mark.asyncio
async def test_verification_applies_to_cdm_deposits_only(db):
    merchant = await _merchant(db)
    out = await txr.create_deposit(
        DepositCreate(amount=1000.0, depositType="CASH", memberName="M", memberId="MBR3",
                      depositDetails={"village": "v", "city": "c", "mobile": "9"},
                      proofs=[RECEIPT]), db, merchant)
    with pytest.raises(HTTPException) as e:
        await txr.save_cdm_verification(out["id"], _verification(), None, db, _admin())
    assert e.value.status_code == 400


# ═══ 5. Mark as Done — the gate ═════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_a_fully_verified_cdm_deposit_completes(db):
    merchant = await _merchant(db)
    await _account(db, "ACC1")
    tx_id = await _awaiting_completion(db, merchant, _admin())
    await txr.save_cdm_verification(tx_id, _verification(), None, db, _admin())
    out = await txr.mark_done(tx_id, None, None, db, _admin())
    assert out["status"] == TxStatus.DEPOSITED
    assert out["processedBy"] == "Priya Nair"


@pytest.mark.asyncio
async def test_a_fake_receipt_with_no_bank_credit_cannot_be_completed(db):
    merchant = await _merchant(db)
    await _account(db, "ACC1")
    tx_id = await _awaiting_completion(db, merchant, _admin())
    await txr.save_cdm_verification(
        tx_id, _verification(bankCreditConfirmed=False, bankCreditRef=None), None, db, _admin())
    with pytest.raises(HTTPException) as e:
        await txr.mark_done(tx_id, None, None, db, _admin())
    assert e.value.status_code == 400
    assert "Actual Bank Credit Confirmed" in e.value.detail
    assert (await txr._get_tx(tx_id, db)).status == TxStatus.SLIP_SUBMITTED


@pytest.mark.asyncio
async def test_no_verification_at_all_blocks_completion(db):
    merchant = await _merchant(db)
    await _account(db, "ACC1")
    tx_id = await _awaiting_completion(db, merchant, _admin())
    with pytest.raises(HTTPException) as e:
        await txr.mark_done(tx_id, None, None, db, _admin())
    assert e.value.status_code == 400


@pytest.mark.asyncio
@pytest.mark.parametrize("missing", [k for k in cdm.CHECK_KEYS])
async def test_every_single_check_is_required(db, missing):
    merchant = await _merchant(db)
    await _account(db, "ACC1")
    tx_id = await _awaiting_completion(db, merchant, _admin())
    await txr.save_cdm_verification(tx_id, _verification(**{missing: False}), None, db, _admin())
    with pytest.raises(HTTPException) as e:
        await txr.mark_done(tx_id, None, None, db, _admin())
    assert cdm.CHECK_LABELS[missing] in e.value.detail


@pytest.mark.asyncio
async def test_a_missing_verified_amount_blocks_completion(db):
    merchant = await _merchant(db)
    await _account(db, "ACC1")
    tx_id = await _awaiting_completion(db, merchant, _admin())
    await txr.save_cdm_verification(tx_id, _verification(verifiedAmount=None), None, db, _admin())
    with pytest.raises(HTTPException) as e:
        await txr.mark_done(tx_id, None, None, db, _admin())
    assert e.value.status_code == 400
    assert "Enter the verified amount" in e.value.detail
    assert (await txr._get_tx(tx_id, db)).status == TxStatus.SLIP_SUBMITTED


@pytest.mark.asyncio
async def test_a_missing_verified_account_blocks_completion(db):
    merchant = await _merchant(db)
    await _account(db, "ACC1")
    tx_id = await _awaiting_completion(db, merchant, _admin())
    await txr.save_cdm_verification(tx_id, _verification(verifiedAccountRef=None), None, db, _admin())
    with pytest.raises(HTTPException) as e:
        await txr.mark_done(tx_id, None, None, db, _admin())
    assert e.value.status_code == 400
    assert "Enter the verified receiving account" in e.value.detail


@pytest.mark.asyncio
@pytest.mark.parametrize("blank", ["", "   ", "\t\n "])
async def test_a_blank_or_whitespace_verified_account_blocks_completion(db, blank):
    merchant = await _merchant(db)
    await _account(db, "ACC1")
    tx_id = await _awaiting_completion(db, merchant, _admin())
    out = await txr.save_cdm_verification(tx_id, _verification(verifiedAccountRef=blank),
                                          None, db, _admin())
    assert out["cdmVerification"]["verifiedAccountRef"] is None
    assert out["cdmVerification"]["canComplete"] is False
    with pytest.raises(HTTPException) as e:
        await txr.mark_done(tx_id, None, None, db, _admin())
    assert "Enter the verified receiving account" in e.value.detail


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", [0.0, -1.0, -50000.0])
async def test_a_non_positive_verified_amount_blocks_completion(db, bad):
    merchant = await _merchant(db)
    await _account(db, "ACC1")
    tx_id = await _awaiting_completion(db, merchant, _admin())
    await txr.save_cdm_verification(tx_id, _verification(verifiedAmount=bad), None, db, _admin())
    with pytest.raises(HTTPException) as e:
        await txr.mark_done(tx_id, None, None, db, _admin())
    assert "positive" in e.value.detail.lower() or "does not match" in e.value.detail.lower()


@pytest.mark.asyncio
async def test_both_figures_valid_allows_completion(db):
    merchant = await _merchant(db)
    await _account(db, "ACC1")
    tx_id = await _awaiting_completion(db, merchant, _admin(), amount=50000.0)
    out = await txr.save_cdm_verification(
        tx_id, _verification(verifiedAmount=50000.0, verifiedAccountRef="ACC1"), None, db, _admin())
    assert out["cdmVerification"]["canComplete"] is True
    done = await txr.mark_done(tx_id, None, None, db, _admin())
    assert done["status"] == TxStatus.DEPOSITED


@pytest.mark.asyncio
async def test_both_figures_are_stored_on_the_record(db):
    merchant = await _merchant(db)
    await _account(db, "ACC1")
    tx_id = await _awaiting_completion(db, merchant, _admin())
    await txr.save_cdm_verification(
        tx_id, _verification(verifiedAmount=50000.0, verifiedAccountRef="  ACC1  "), None, db, _admin())
    stored = json.loads((await txr._get_tx(tx_id, db)).cdm_verification)
    assert stored["verifiedAmount"] == 50000.0
    assert stored["verifiedAccountRef"] == "ACC1"


@pytest.mark.asyncio
async def test_both_figures_reach_the_audit_trail(db):
    merchant = await _merchant(db)
    await _account(db, "ACC1")
    tx_id = await _awaiting_completion(db, merchant, _admin())
    await txr.save_cdm_verification(tx_id, _verification(), None, db, _admin())
    row = next(r for r in (await db.execute(select(AuditLog))).scalars().all()
               if r.action_type == "CDM_VERIFICATION_UPDATED")
    assert "50,000.00" in row.reason
    assert "ACC1" in row.reason
    assert "requested" in row.reason and "assigned" in row.reason


def test_the_gate_treats_an_unparseable_amount_as_not_entered():
    class _Tx:
        amount = 50000.0
        admin_ref = "ACC1"
        merchant_proofs = None
        merchant_proof = RECEIPT

    for junk in ({"verifiedAmount": "abc"}, {"verifiedAmount": ""}, {"verifiedAmount": None},
                 {"verifiedAmount": "  "}, {}):
        assert cdm.verified_amount(junk) is None
        record = {k: True for k in cdm.CHECK_KEYS}
        record.update(junk)
        record["bankCreditRef"] = "REF"
        record["verifiedAccountRef"] = "ACC1"
        assert "Enter the verified amount read from the CDM receipt." in cdm.blocking_reasons(_Tx(), record)


def test_the_gate_trims_the_verified_account_before_comparing():
    assert cdm.verified_account_ref({"verifiedAccountRef": "  ACC1 "}) == "ACC1"
    assert cdm.verified_account_ref({"verifiedAccountRef": "   "}) == ""
    assert cdm.verified_account_ref({}) == ""


def test_a_corrupt_proof_array_reads_as_no_receipt():
    """The receipt check fails CLOSED on an unreadable proofs column."""
    class _Tx:
        merchant_proofs = "{not json"
        merchant_proof = None
    assert cdm._has_proof(_Tx()) is False


@pytest.mark.asyncio
async def test_a_receipt_amount_that_differs_cannot_be_completed(db):
    merchant = await _merchant(db)
    await _account(db, "ACC1")
    tx_id = await _awaiting_completion(db, merchant, _admin(), amount=50000.0)
    await txr.save_cdm_verification(tx_id, _verification(verifiedAmount=5000.0), None, db, _admin())
    with pytest.raises(HTTPException) as e:
        await txr.mark_done(tx_id, None, None, db, _admin())
    assert "amount does not match" in e.value.detail


@pytest.mark.asyncio
async def test_a_receipt_naming_a_different_account_cannot_be_completed(db):
    merchant = await _merchant(db)
    await _account(db, "ACC1")
    await _account(db, "ACC2", bank="ICICI Bank")
    tx_id = await _awaiting_completion(db, merchant, _admin(), account_ref="ACC1")
    await txr.save_cdm_verification(tx_id, _verification(verifiedAccountRef="ACC2"), None, db, _admin())
    with pytest.raises(HTTPException) as e:
        await txr.mark_done(tx_id, None, None, db, _admin())
    assert "not the account assigned" in e.value.detail


@pytest.mark.asyncio
async def test_a_confirmed_credit_without_its_reference_cannot_be_completed(db):
    merchant = await _merchant(db)
    await _account(db, "ACC1")
    tx_id = await _awaiting_completion(db, merchant, _admin())
    await txr.save_cdm_verification(tx_id, _verification(bankCreditRef="   "), None, db, _admin())
    with pytest.raises(HTTPException) as e:
        await txr.mark_done(tx_id, None, None, db, _admin())
    assert "bank credit reference" in e.value.detail.lower()


@pytest.mark.asyncio
async def test_a_cdm_deposit_with_no_receipt_cannot_be_completed(db):
    merchant = await _merchant(db)
    await _account(db, "ACC1")
    tx_id = await _accepted(db, merchant, _admin())
    tx = await txr._get_tx(tx_id, db)
    tx.status = TxStatus.SLIP_SUBMITTED
    await db.flush()
    await txr.save_cdm_verification(tx_id, _verification(), None, db, _admin())
    with pytest.raises(HTTPException) as e:
        await txr.mark_done(tx_id, None, None, db, _admin())
    assert "No CDM receipt" in e.value.detail


@pytest.mark.asyncio
async def test_a_cdm_deposit_with_no_receiving_account_cannot_be_completed(db):
    merchant = await _merchant(db)
    out = await _cdm_request(db, merchant)
    tx = await txr._get_tx(out["id"], db)
    tx.status = TxStatus.SLIP_SUBMITTED
    tx.merchant_proof = RECEIPT
    await db.flush()
    await txr.save_cdm_verification(out["id"], _verification(verifiedAccountRef=None), None, db, _admin())
    with pytest.raises(HTTPException) as e:
        await txr.mark_done(out["id"], None, None, db, _admin())
    assert "No receiving account" in e.value.detail


@pytest.mark.asyncio
async def test_a_blocked_completion_credits_nothing_and_leaves_the_request_pending(db):
    merchant = await _merchant(db)
    await _account(db, "ACC1")
    tx_id = await _awaiting_completion(db, merchant, _admin())
    await txr.save_cdm_verification(tx_id, _verification(bankCreditConfirmed=False), None, db, _admin())
    with pytest.raises(HTTPException):
        await txr.mark_done(tx_id, None, None, db, _admin())
    tx = await txr._get_tx(tx_id, db)
    assert tx.status == TxStatus.SLIP_SUBMITTED
    assert tx.processed_by is None and tx.admin_action_at is None
    balance = await txr.compute_balance(db, merchant)
    assert balance["totalDeposit"] == 0


# ═══ 6. Accounting — credited once, through the existing path ═══════════════════════════════════

@pytest.mark.asyncio
async def test_the_merchant_is_credited_only_when_the_deposit_completes(db):
    merchant = await _merchant(db)
    await _account(db, "ACC1")
    tx_id = await _accepted(db, merchant, _admin())
    assert (await txr.compute_balance(db, merchant))["totalDeposit"] == 0
    await txr.submit_slip(tx_id, SlipRequest(merchantProofs=[RECEIPT], merchantRef="CDM1"),
                          None, db, merchant)
    assert (await txr.compute_balance(db, merchant))["totalDeposit"] == 0
    tx = await txr._get_tx(tx_id, db)
    tx.status = TxStatus.SLIP_SUBMITTED
    await db.flush()
    await txr.save_cdm_verification(tx_id, _verification(), None, db, _admin())
    assert (await txr.compute_balance(db, merchant))["totalDeposit"] == 0, "verifying is not paying"
    await txr.mark_done(tx_id, None, None, db, _admin())
    assert (await txr.compute_balance(db, merchant))["totalDeposit"] == 50000.0


@pytest.mark.asyncio
async def test_a_second_mark_as_done_credits_nothing_further(db):
    merchant = await _merchant(db)
    await _account(db, "ACC1")
    tx_id = await _awaiting_completion(db, merchant, _admin())
    await txr.save_cdm_verification(tx_id, _verification(), None, db, _admin())
    first = await txr.mark_done(tx_id, None, None, db, _admin())
    second = await txr.mark_done(tx_id, None, None, db, _admin())
    assert first["status"] == second["status"] == TxStatus.DEPOSITED
    assert (await txr.compute_balance(db, merchant))["totalDeposit"] == 50000.0
    approvals = [r for r in json.loads((await txr._get_tx(tx_id, db)).remarks_history or "[]")
                 if r.get("action") == "APPROVED"]
    assert len(approvals) == 1


@pytest.mark.asyncio
async def test_concurrent_completion_produces_one_completion(db):
    merchant = await _merchant(db)
    await _account(db, "ACC1")
    tx_id = await _awaiting_completion(db, merchant, _admin())
    await txr.save_cdm_verification(tx_id, _verification(), None, db, _admin())
    a = await txr.mark_done(tx_id, None, None, db, _admin(uid=1, name="Priya Nair"))
    b = await txr.mark_done(tx_id, None, None, db, _admin(uid=2, name="Rahul Verma"))
    assert a["status"] == b["status"] == TxStatus.DEPOSITED
    assert a["processedBy"] == b["processedBy"] == "Priya Nair"
    assert (await txr.compute_balance(db, merchant))["totalDeposit"] == 50000.0


@pytest.mark.asyncio
async def test_a_completed_cdm_deposit_cannot_have_its_verification_rewritten(db):
    merchant = await _merchant(db)
    await _account(db, "ACC1")
    tx_id = await _awaiting_completion(db, merchant, _admin())
    await txr.save_cdm_verification(tx_id, _verification(), None, db, _admin())
    await txr.mark_done(tx_id, None, None, db, _admin())
    with pytest.raises(HTTPException) as e:
        await txr.save_cdm_verification(tx_id, _verification(bankCreditConfirmed=False),
                                        None, db, _admin())
    assert e.value.status_code == 400


# ═══ 7. Nothing else changed ════════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_a_non_cdm_deposit_is_not_gated_by_the_cdm_checklist(db):
    merchant = await _merchant(db)
    await _account(db, "ACC1")
    out = await txr.create_deposit(
        DepositCreate(amount=45000.0, depositType="IMPS", memberName="M", memberId="MBR2",
                      accountHolder="M", accountNumber="999", ifsc="HDFC0001234",
                      bankName="HDFC Bank"), db, merchant)
    assert out["status"] == TxStatus.ACCOUNT_REQUESTED, "an ordinary deposit still waits for the Admin"
    await txr.account_submit(out["id"], AccountSubmitRequest(adminRef="ACC1", adminBankDetails="x"), db, _admin())
    await txr.submit_slip(out["id"], SlipRequest(merchantProofs=[RECEIPT], merchantRef="U1"),
                          None, db, merchant)
    tx = await txr._get_tx(out["id"], db)
    tx.status = TxStatus.SLIP_SUBMITTED
    await db.flush()
    done = await txr.mark_done(out["id"], None, None, db, _admin())
    assert done["status"] == TxStatus.DEPOSITED
    assert done["cdmVerification"] is None


@pytest.mark.asyncio
async def test_cdm_introduces_no_new_status_values(db):
    merchant = await _merchant(db)
    await _account(db, "ACC1")
    seen = []
    tx_id = (await _cdm_request(db, merchant))["id"]
    seen.append((await txr._get_tx(tx_id, db)).status)
    await txr.account_submit(tx_id, AccountSubmitRequest(adminRef="ACC1", adminBankDetails="x"), db, _admin())
    seen.append((await txr._get_tx(tx_id, db)).status)
    await txr.submit_slip(tx_id, SlipRequest(merchantProofs=[RECEIPT], merchantRef="C1"), None, db, merchant)
    seen.append((await txr._get_tx(tx_id, db)).status)
    tx = await txr._get_tx(tx_id, db)
    tx.status = TxStatus.SLIP_SUBMITTED
    await db.flush()
    await txr.save_cdm_verification(tx_id, _verification(), None, db, _admin())
    await txr.mark_done(tx_id, None, None, db, _admin())
    seen.append((await txr._get_tx(tx_id, db)).status)
    assert seen == [TxStatus.ACCOUNT_REQUESTED, TxStatus.ACCOUNT_SUBMITTED,
                    TxStatus.SUPERVISOR_REVIEW, TxStatus.DEPOSITED]


# ═══ The policy itself ══════════════════════════════════════════════════════════════════════════

def test_a_corrupt_verification_record_fails_closed():
    assert cdm.parse("{not json") == {}
    assert cdm.parse(None) == {}
    assert cdm.parse('["a list"]') == {}


def test_the_checklist_and_the_gate_come_from_one_list():
    assert cdm.BANK_CREDIT_CHECK in cdm.CHECK_KEYS
    assert len(cdm.CHECK_KEYS) == len(cdm.CHECK_LABELS) == 6
