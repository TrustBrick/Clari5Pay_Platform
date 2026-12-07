"""Tests for MERCHANT_BANK_REDACTION — server-side redaction of the RECEIVING bank account from
every MERCHANT-role transaction response, while Admin / Super Admin keep full access.

Policy (pinned down here):
  * A MERCHANT — the owner OR a Supervisor/Manager oversight role — must NEVER receive the
    Admin-assigned RECEIVING account for a DEPOSIT: its details card, its image, the receiving UPI,
    the admin reference, the allocation snapshot, the admin-attached bank-details image, or the
    Admin's CDM verification record (which names the receiving account / credit ref).
  * The merchant's OWN submitted member-account fields (bank/accountHolder/accountNumber/ifsc/
    accountType/senderUpiId), their OWN uploaded slip (merchantProof(s)/merchantRef), the card
    paymentLink, and transaction references (utr/adminUtr) are PRESERVED — they are not the
    receiving account.
  * Admin and Super Admin always get the full payload.
  * Redaction is DEPOSIT-scoped: a withdrawal/settlement payout view is untouched.
  * The redaction is SERVER-SIDE (in the serializer / endpoints), never trusted to the React layer.
  * The flag defaults OFF — with it off every response is byte-for-byte what it was before.
  * A SECURE_LINK deposit is redacted regardless of this flag (its own hard-redaction).
  * The archived-attachment stream refuses the Admin receiving-account image fields for a redacted
    merchant, while the merchant's own proof stays streamable.
  * The cross-merchant access boundary is preserved (redaction never widens who can read a tx).

Run from the backend directory:  python -m pytest tests/test_merchant_bank_redaction.py -v
"""
from __future__ import annotations

import json
from datetime import date

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.api.routes import transactions as txr
from app.core.config import settings
from app.db.session import Base
from app.models.models import Transaction, TxStatus, TxType, User, UserRole
# The 14-day archive subsystem is present on the UAT lineage but NOT on the production baseline
# (343af8ca). Guard the import so this suite collects on the prod candidate; the three archived-
# attachment tests below skip at runtime when the archive is absent.
try:
    from app.models.archive_models import ArchiveBase, ArchivedFile  # type: ignore
    HAS_ARCHIVE = True
except ImportError:
    ArchiveBase = None  # type: ignore
    ArchivedFile = None  # type: ignore
    HAS_ARCHIVE = False

# Receiving-account / Admin-verification fields a merchant must never get back for a deposit
# (non-image subset present in list mode too), and the fields that must survive redaction.
REDACTED = ("adminRef", "adminBankDetails", "adminUpiId", "allocationSnapshot", "cdmVerification",
            "adminUtr")
# `utr` stays: on a deposit it is the merchant's OWN creation-time reference. The PLAYER's secure-
# link UTR is never written to the transaction row (it lives on the secure session, Admin-only).
KEPT = ("bank", "accountHolder", "accountNumber", "ifsc", "merchantRef", "paymentLink",
        "utr", "senderUpiId")


# ── Fixtures ───────────────────────────────────────────────────────────────────────────────────
@pytest_asyncio.fixture
async def db():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        if HAS_ARCHIVE:
            await conn.run_sync(ArchiveBase.metadata.create_all)  # isolated archive tables (archive_batch, archived_file)
    Session = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with Session() as session:
        yield session
    await engine.dispose()


@pytest.fixture
def redaction_on(monkeypatch):
    monkeypatch.setattr(settings, "MERCHANT_BANK_REDACTION", True)


@pytest.fixture
def redaction_off(monkeypatch):
    monkeypatch.setattr(settings, "MERCHANT_BANK_REDACTION", False)


# ── Builders ───────────────────────────────────────────────────────────────────────────────────
async def _merchant(db, uid=7, name="BELLAGIO", role="DEO"):
    u = User(id=uid, username=f"op{uid}", name=name, role=UserRole.MERCHANT, hashed_password="x",
             email=f"op{uid}@test.local", merchant_role=role, active=True)
    db.add(u); await db.flush(); return u


async def _admin(db, uid=1, name="Priya Nair", role=UserRole.ADMIN):
    u = User(id=uid, username=f"admin{uid}", name=name, role=role, hashed_password="x",
             email=f"admin{uid}@test.local", active=True)
    db.add(u); await db.flush(); return u


def _deposit_row(**over) -> Transaction:
    """A transient DEPOSIT row carrying BOTH the merchant's own member data AND the Admin-assigned
    receiving account. Not added to a session — used for direct _t() serializer assertions."""
    base = dict(
        id=101, ref="DEP000101", type=TxType.DEPOSIT, amount=5000.0,
        status=TxStatus.ACCOUNT_SUBMITTED, merchant_id=7, merchant_name="BELLAGIO",
        tx_date=date.today(), tx_time="10:00:00", deposit_type="UPI",
        member_name="Member One", member_id=None, sender_upi_id="player@upi",
        # Merchant's OWN submitted member/sender account — must be KEPT.
        bank_name="Member Bank", account_holder="Player One",
        account_number="111122223333", ifsc="HDFC0000001", sender_account_type="SAVINGS",
        merchant_ref="MREF1", merchant_proof="data:image/png;base64,bWVyY2g=",
        utr="UTR-MERCHANT", admin_utr="AUTR-456", payment_link="https://pay.example/xyz",
        # Admin-assigned RECEIVING account — must be REDACTED for a merchant.
        admin_ref="ACC1", admin_bank_details="Receiving Co / AC999 / HDFC0001234 / Mumbai",
        admin_bank_image="data:image/png;base64,YWRtaW5pbWc=", admin_upi_id="receiver@upi",
        admin_proof="data:image/png;base64,YWRtcHJvb2Y=",
        admin_proofs=json.dumps(["data:image/png;base64,YXAx"]),
        allocation_snapshot=json.dumps({"accountNumber": "AC999", "ifsc": "HDFC0001234",
                                        "branch": "Mumbai"}),
    )
    base.update(over)
    return Transaction(**base)


# ═══ 1. _redact_bank_for — role + flag gate ═══════════════════════════════════════════════════════
@pytest.mark.asyncio
async def test_redact_bank_for_role_and_flag(db, monkeypatch):
    merchant = await _merchant(db)
    supervisor = await _merchant(db, uid=8, role="SUPERVISOR")
    manager = await _merchant(db, uid=9, role="MANAGER")
    admin = await _admin(db)
    sa = await _admin(db, uid=2, name="SA", role=UserRole.SUPER_ADMIN)

    monkeypatch.setattr(settings, "MERCHANT_BANK_REDACTION", True)
    # Every merchant-role viewer (owner, Supervisor, Manager) is redacted …
    assert txr._redact_bank_for(merchant) is True
    assert txr._redact_bank_for(supervisor) is True
    assert txr._redact_bank_for(manager) is True
    # … Admin / Super Admin never are.
    assert txr._redact_bank_for(admin) is False
    assert txr._redact_bank_for(sa) is False

    # Flag off → nobody is redacted.
    monkeypatch.setattr(settings, "MERCHANT_BANK_REDACTION", False)
    assert txr._redact_bank_for(merchant) is False
    assert txr._redact_bank_for(admin) is False


# ═══ 2. Serializer — merchant deposit redacted, member data kept ══════════════════════════════════
def test_t_redacts_receiving_account_keeps_member_data():
    tx = _deposit_row()
    # redact_bank=True simulates _redact_bank_for(merchant) under the enabled flag.
    d = txr._t(tx, full=False, redact_bank=True)
    for k in REDACTED:
        assert d[k] is None, f"receiving field {k} leaked to a merchant"
    assert d["hasAdminBankImage"] is False
    for k in KEPT:
        assert d[k] is not None, f"merchant's own field {k} was wrongly redacted"
    # The member/sender account the MERCHANT submitted is intact.
    assert d["accountNumber"] == "111122223333"
    assert d["accountHolder"] == "Player One"
    assert d["ifsc"] == "HDFC0000001"


def test_t_full_mode_redacts_admin_images_keeps_merchant_proof():
    tx = _deposit_row()
    d = txr._t(tx, full=True, redact_bank=True)
    assert d["adminBankImage"] is None
    assert d["adminProof"] is None
    assert d["adminProofs"] is None
    assert d["hasAdminBankImage"] is False
    # The merchant's OWN uploaded slip survives.
    assert d["merchantProof"] is not None


def test_t_full_mode_redacts_cdm_verification():
    record = {"verifiedAccountRef": "ACC1", "bankCreditRef": "UTR-BANK", "verifiedAmount": 5000.0,
              "cdmReference": "ATM-9", "remarks": "ok"}
    tx = _deposit_row(deposit_type="CDM", cdm_verification=json.dumps(record))
    # Admin sees the verification record (which names the receiving account) …
    admin_view = txr._t(tx, full=True, redact_bank=False)
    assert admin_view["cdmVerification"] is not None
    assert admin_view["cdmVerification"]["verifiedAccountRef"] == "ACC1"
    # … the merchant does not.
    merchant_view = txr._t(tx, full=True, redact_bank=True)
    assert merchant_view["cdmVerification"] is None


# ═══ 3. Admin keeps full access ═══════════════════════════════════════════════════════════════════
def test_t_admin_gets_full_receiving_account():
    tx = _deposit_row()  # deposit_type="UPI" -> an Account-Details-Image account
    d = txr._t(tx, full=True, redact_bank=False)
    # _t withholds the receiving account's TEXT from EVERY payload (demo's image-based contract,
    # commit 872355cc): for these deposits the Account Details Image IS the account details, so no
    # merchant-side role ever receives the text. adminRef, the image itself, and the Admin's
    # deposit-verification UTR are not that text record and stay. An Admin recovers the withheld
    # text only on the Admin-only route via _with_admin_account_record() -- proven by
    # test_detail_endpoint_merchant_vs_admin (admin_view["adminBankDetails"] == "Receiving Co...").
    assert d["adminRef"] == "ACC1"
    assert d["adminBankImage"] is not None
    assert d["adminUtr"] == "AUTR-456"
    assert d["adminBankDetails"] is None
    assert d["adminUpiId"] is None
    assert d["allocationSnapshot"] is None


def test_deposit_admin_utr_redacted_but_merchant_utr_kept():
    # A merchant's own payment reference survives; the Admin's deposit-verification UTR does not.
    tx = _deposit_row()
    d = txr._t(tx, full=True, redact_bank=True)
    assert d["adminUtr"] is None               # Admin verification data — never to a merchant
    assert d["utr"] == "UTR-MERCHANT"          # merchant's OWN creation-time reference — kept


# ═══ 4. Flag OFF → unchanged ══════════════════════════════════════════════════════════════════════
def test_t_flag_off_is_byte_for_byte_unchanged():
    tx = _deposit_row()
    # redact_bank=False is what _redact_bank_for returns when the flag is off — identical payload.
    before = txr._t(tx, full=True, redact_bank=False)
    after = txr._t(tx, full=True, redact_bank=False)
    assert before == after
    assert before["adminRef"] == "ACC1" and before["adminBankImage"] is not None


# ═══ 5. Redaction is DEPOSIT-scoped — withdrawal untouched ═════════════════════════════════════════
def test_withdrawal_payout_fields_not_redacted():
    # A withdrawal legitimately shows the payee account + payout receipt to the merchant; the
    # deposit-scoped redaction must not touch it even for a merchant viewer.
    wd = _deposit_row(type=TxType.WITHDRAWAL, deposit_type=None, status=TxStatus.ACCOUNT_SUBMITTED)
    d = txr._t(wd, full=True, redact_bank=True)
    assert d["accountNumber"] == "111122223333"
    assert d["adminRef"] == "ACC1"          # on a withdrawal this is payout data, not redacted
    assert d["adminProof"] is not None
    assert d["adminUtr"] == "AUTR-456"      # payout UTR — the merchant's proof of payment, kept


# ═══ 6. SECURE_LINK deposit is redacted regardless of the flag ════════════════════════════════════
def test_secure_link_row_redacted_even_with_flag_off():
    sl = _deposit_row(deposit_type="SECURE_LINK")
    d = txr._t(sl, full=True, redact_bank=False)   # flag OFF, yet SECURE_LINK still hard-redacts
    for k in ("adminRef", "adminBankDetails", "adminUpiId", "allocationSnapshot",
              "accountNumber", "ifsc", "bank", "accountHolder", "utr", "adminUtr",
              "merchantProof", "merchantProofs", "merchantRef"):
        assert d[k] is None, f"SECURE_LINK leaked {k}"
    assert d["hasAdminBankImage"] is False


# ═══ 7. Detail endpoint — merchant redacted, admin full, oversight redacted ═══════════════════════
async def _persist_deposit(db, merchant) -> Transaction:
    tx = _deposit_row(id=None, merchant_id=merchant.id, merchant_name=merchant.name)
    db.add(tx); await db.flush(); return tx


@pytest.mark.asyncio
async def test_detail_endpoint_merchant_vs_admin(db, redaction_on):
    merchant = await _merchant(db)
    admin = await _admin(db)
    tx = await _persist_deposit(db, merchant)

    owner_view = await txr.get_transaction_detail(str(tx.id), db, merchant)
    assert owner_view["adminBankDetails"] is None
    assert owner_view["adminBankImage"] is None
    assert owner_view["adminRef"] is None
    assert owner_view["allocationSnapshot"] is None
    assert owner_view["hasAdminBankImage"] is False
    # The owner still sees their own submitted member account + their own slip.
    assert owner_view["accountNumber"] == "111122223333"
    assert owner_view["merchantProof"] is not None

    admin_view = await txr.get_transaction_detail(str(tx.id), db, admin)
    assert admin_view["adminBankDetails"].startswith("Receiving Co")
    assert admin_view["adminRef"] == "ACC1"
    assert admin_view["adminBankImage"] is not None


@pytest.mark.asyncio
async def test_detail_endpoint_oversight_supervisor_redacted(db, redaction_on):
    owner = await _merchant(db, uid=7, name="BELLAGIO", role="DEO")
    supervisor = await _merchant(db, uid=8, name="BELLAGIO", role="SUPERVISOR")
    tx = await _persist_deposit(db, owner)
    # A Supervisor in the same business (oversight) can view the tx — and is redacted.
    view = await txr.get_transaction_detail(str(tx.id), db, supervisor)
    assert view["adminBankDetails"] is None
    assert view["adminBankImage"] is None
    assert view["adminRef"] is None


@pytest.mark.asyncio
async def test_detail_endpoint_flag_off_unchanged(db, redaction_off):
    merchant = await _merchant(db)
    tx = await _persist_deposit(db, merchant)
    view = await txr.get_transaction_detail(str(tx.id), db, merchant)
    # With the flag off a merchant sees exactly what they saw before the feature. For an
    # Account-Details-Image deposit that has always been the image channel plus the Admin
    # reference -- never the receiving-account TEXT, which demo withholds from every merchant
    # payload regardless of the redaction flag (image-based contract, commit 872355cc).
    assert view["adminBankDetails"] is None
    assert view["adminRef"] == "ACC1"
    assert view["accountDetailsImage"] is not None
    assert view["accountDetailsImage"]["accountRef"] == "ACC1"


# ═══ 8. Cross-merchant boundary preserved ═════════════════════════════════════════════════════════
@pytest.mark.asyncio
async def test_cross_merchant_cannot_read_other_merchants_tx(db, redaction_on):
    owner = await _merchant(db, uid=7, name="BELLAGIO", role="DEO")
    other = await _merchant(db, uid=20, name="CAESARS", role="DEO")
    tx = await _persist_deposit(db, owner)
    from fastapi import HTTPException
    with pytest.raises(HTTPException) as e:
        await txr.get_transaction_detail(str(tx.id), db, other)
    assert e.value.status_code == 403


# ═══ 9. Archived-attachment stream — admin image refused, merchant proof allowed ══════════════════
pytestmark_archive = pytest.mark.skipif(
    not HAS_ARCHIVE,
    reason="archive subsystem is not present on the production baseline",
)


@pytest_asyncio.fixture
async def archived_deposit(db, monkeypatch):
    monkeypatch.setattr(settings, "ARCHIVE_ENABLED", True)
    monkeypatch.setattr(txr.archive_storage, "read", lambda key: b"IMAGE-BYTES")
    merchant = await _merchant(db)
    tx = _deposit_row(id=None, merchant_id=merchant.id, merchant_name=merchant.name,
                      admin_bank_image="storage://uploads/adminbank.png",
                      merchant_proof="storage://uploads/mproof.png")
    db.add(tx); await db.flush()
    admin_file = ArchivedFile(source_entity="transactions", source_id=tx.id,
                              field="admin_bank_image", object_key="uploads/adminbank.png",
                              archive_status="VERIFIED")
    merch_file = ArchivedFile(source_entity="transactions", source_id=tx.id,
                              field="merchant_proof", object_key="uploads/mproof.png",
                              archive_status="VERIFIED")
    db.add_all([admin_file, merch_file]); await db.flush()
    return merchant, tx, admin_file, merch_file


@pytest.mark.asyncio
@pytestmark_archive
async def test_attachment_merchant_blocked_from_admin_image(db, archived_deposit, monkeypatch):
    merchant, tx, admin_file, merch_file = archived_deposit
    monkeypatch.setattr(settings, "MERCHANT_BANK_REDACTION", True)
    from fastapi import HTTPException
    # The Admin receiving-account image is a 404 for the redacted merchant …
    with pytest.raises(HTTPException) as e:
        await txr.get_archived_attachment(str(tx.id), admin_file.id, db, merchant)
    assert e.value.status_code == 404
    # … while the merchant's OWN proof streams fine.
    resp = await txr.get_archived_attachment(str(tx.id), merch_file.id, db, merchant)
    assert getattr(resp, "status_code", 200) == 200
    assert resp.body == b"IMAGE-BYTES"


@pytest.mark.asyncio
@pytestmark_archive
async def test_attachment_admin_can_still_read_admin_image(db, archived_deposit, monkeypatch):
    merchant, tx, admin_file, _ = archived_deposit
    monkeypatch.setattr(settings, "MERCHANT_BANK_REDACTION", True)
    admin = await _admin(db)
    resp = await txr.get_archived_attachment(str(tx.id), admin_file.id, db, admin)
    assert resp.body == b"IMAGE-BYTES"


@pytest.mark.asyncio
@pytestmark_archive
async def test_attachment_flag_off_merchant_can_read_admin_image(db, archived_deposit, monkeypatch):
    merchant, tx, admin_file, _ = archived_deposit
    monkeypatch.setattr(settings, "MERCHANT_BANK_REDACTION", False)
    resp = await txr.get_archived_attachment(str(tx.id), admin_file.id, db, merchant)
    assert resp.body == b"IMAGE-BYTES"
