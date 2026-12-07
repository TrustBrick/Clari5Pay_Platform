"""Production secure-link lifecycle harness — manual account-assignment path.

Added for the production port (it does NOT replace tests/test_secure_payments.py, which is part of
the uncommitted graft and is preserved as-is). That file cannot be collected on the production
baseline because it imports the 14-day archive feature (`app.core.archive_storage`,
`app.models.archive_models`) at module load, and the archive feature does not exist on this stack.
This module is deliberately ARCHIVE-FREE: it imports nothing archive-related, so it collects and
runs on the production baseline and lets the manual-assignment lifecycle be validated without
pulling in unrelated archive functionality.

It drives the real FastAPI app over ASGI with an application-shaped `get_db` (one session per
request, autoflush off, commit on success / rollback on error), exactly like the graft harness.

Lifecycle under test (manual Admin assignment — production has no automatic allocation):

    merchant creates an ordinary UPI/IMPS/NEFT/RTGS/BANK deposit  (ACCOUNT_REQUESTED)
        → Admin assigns a managed account on the normal deposit screen  (account-submit)
            → a secure link is generated against that same deposit     (ACCOUNT_SUBMITTED)
        → player opens the link, is shown the account, submits UTR + proof  (SLIP_SUBMITTED)
    → Admin marks it deposited / rejects / flags, or the merchant cancels, or the Admin revokes.

Several of these assertions are expected to FAIL until the lifecycle write-path is wired into the
transaction routes (assignment issuance, the secure-side approve/reject/flag/cancel branches and the
revoke route); the redaction assertions should pass already. Run:

    python -m pytest tests/test_secure_prod_lifecycle.py -v
"""
from __future__ import annotations

import base64
import json
from datetime import date
from types import SimpleNamespace

import httpx
import pytest
import pytest_asyncio
from cryptography.fernet import Fernet
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

import main
from app.api.routes import transactions as txr
from app.core import ratelimit
from app.core.config import settings
from app.core.security import create_access_token
from app.db.session import Base, get_db
from app.models.models import (
    AccountMaster, AccountType, SecurePaymentSession, Transaction, TxStatus, User, UserRole,
)
from app.services import secure_payments as svc

PNG = "data:image/png;base64," + base64.b64encode(b"player-screenshot-bytes").decode()
UTR = "UTR998877665544"
BASE = "https://pay.test"
CHROME = {"user-agent": "Mozilla/5.0 Chrome"}

# The receiving account's secrets — none of these may ever surface in a merchant-side payload.
ACC = dict(account_number="990011223344556", ifsc_code="HDFC0001234", bank_name="HDFC Bank",
           account_name="Northwind Receivers")
# A second managed receiving account, used for the reissue tests (assign ACC1, then reissue to ACC2).
# Distinct secrets so a reissue that fails to swap the immutable snapshot would show up as a leak.
# NB: must not collide with the member's own sender bank in _deposit_body ("ICICI Bank"/ICIC...),
# which legitimately appears in merchant payloads — else _assert_no_secrets false-positives on it.
ACC2 = dict(account_number="770066554433221", ifsc_code="UTIB0004321", bank_name="Axis Bank",
            account_name="Southwind Collections")
SECRETS = list(ACC.values()) + list(ACC2.values()) + ["ACC1", "ACC2", UTR]


@pytest_asyncio.fixture
async def env(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{(tmp_path / 'spprod.db').as_posix()}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    Session = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False, autoflush=False)

    async def _get_db():
        async with Session() as session:
            try:
                yield session
                await session.commit()
            except Exception:
                await session.rollback()
                raise

    counter = {"n": 0}

    async def fake_next_ref(db, kind, code=None):
        counter["n"] += 1
        return f"DEP{counter['n']:06d}"

    async def unlimited(key, limit, window):
        return True, 0

    monkeypatch.setattr(txr, "_next_ref", fake_next_ref)
    monkeypatch.setattr(ratelimit, "_allow", unlimited)
    monkeypatch.setattr(settings, "SECURE_LINKS_ENABLED", True)
    monkeypatch.setattr(settings, "SECURE_LINK_BASE_URL", BASE)
    monkeypatch.setattr(settings, "SECURE_LINK_ENC_KEY", Fernet.generate_key().decode())
    main.app.dependency_overrides[get_db] = _get_db

    async with Session() as db:
        db.add_all([
            User(id=1, username="u1", name="Priya Nair", role=UserRole.ADMIN, hashed_password="x",
                 email="u1@test.local", active=True),
            User(id=7, username="u7", name="BELLAGIO", role=UserRole.MERCHANT, hashed_password="x",
                 email="u7@test.local", active=True, merchant_role="DEO", pay_in="DEP"),
            User(id=20, username="u20", name="OTHERCO", role=UserRole.MERCHANT, hashed_password="x",
                 email="u20@test.local", active=True, merchant_role="DEO", pay_in="DEP"),
        ])
        db.add(AccountMaster(
            reference_number="ACC1", branch="Mumbai", account_type=AccountType.CURRENT,
            status="ACTIVE", created_date=date.today(), created_time="10:00:00",
            highest_credit=500000.0, highest_debit=50000.0, **ACC))
        db.add(AccountMaster(
            reference_number="ACC2", branch="Pune", account_type=AccountType.CURRENT,
            status="ACTIVE", created_date=date.today(), created_time="10:00:00",
            highest_credit=500000.0, highest_debit=50000.0, **ACC2))
        await db.commit()

    clients: list[httpx.AsyncClient] = []

    def client(uid=None):
        headers = dict(CHROME)
        if uid is not None:
            headers["Authorization"] = f"Bearer {create_access_token({'sub': str(uid)})}"
        c = httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app),
                              base_url="https://api.test", headers=headers)
        clients.append(c)
        return c

    yield SimpleNamespace(Session=Session, client=client,
                          admin=client(1), merchant=client(7), stranger=client(20))

    for c in clients:
        await c.aclose()
    main.app.dependency_overrides.pop(get_db, None)
    await engine.dispose()


# ── Flow helpers ────────────────────────────────────────────────────────────────────────────────
def _deposit_body(method="IMPS", amount=5000.0, member="player123"):
    body = {"amount": amount, "depositType": method, "memberId": member,
            "memberName": "Ravi Kumar", "accountType": "CURRENT"}
    if method == "UPI":
        body["senderUpiId"] = "ravi.sender@okaxis"
    else:
        body.update(accountNumber="111122223333", ifsc="ICIC0000111", bankName="ICICI Bank",
                    accountHolder="Ravi Kumar")
    return body


async def _create(env, method="IMPS", **kw):
    r = await env.merchant.post("/api/transactions/deposit", json=_deposit_body(method, **kw))
    assert r.status_code == 200, r.text
    row = r.json()
    return SimpleNamespace(row=row, ref=row["ref"], txn=row["id"],
                           tx_id=int(row["id"].replace("TXN", "").lstrip("0")))


async def _assign(env, req, account="ACC1"):
    """The Admin's normal account send — for an eligible deposit this must generate the link."""
    return await env.admin.post(f"/api/transactions/{req.txn}/account-submit",
                                json={"adminRef": account})


async def _merchant_detail(env, req, client=None):
    r = await (client or env.merchant).get(f"/api/transactions/{req.txn}/detail")
    assert r.status_code == 200, r.text
    return r.json()


async def _db_tx(env, req) -> Transaction:
    async with env.Session() as db:
        tx = (await db.execute(select(Transaction).where(Transaction.id == req.tx_id))).scalar_one()
        # admin_bank_image / admin_proof are deferred columns — load them explicitly (async can't
        # lazy-load on attribute access) so assertions can read them after the session closes.
        await db.refresh(tx, attribute_names=["admin_bank_image", "admin_proof"])
        return tx


async def _db_session(env, req) -> SecurePaymentSession | None:
    async with env.Session() as db:
        return (await db.execute(
            select(SecurePaymentSession)
            .where(SecurePaymentSession.transaction_id == req.tx_id)
            .order_by(SecurePaymentSession.id.desc()).limit(1))).scalar_one_or_none()


async def _all_sessions(env, req) -> list[SecurePaymentSession]:
    """Every session a deposit has owned, oldest → newest (reissue appends newer rows)."""
    async with env.Session() as db:
        return list((await db.execute(
            select(SecurePaymentSession)
            .where(SecurePaymentSession.transaction_id == req.tx_id)
            .order_by(SecurePaymentSession.id.asc()))).scalars().all())


async def _link_and_open(env, req):
    """Read the merchant's link, then open + activate the player session; returns (player, csrf)."""
    detail = await _merchant_detail(env, req)
    link = detail.get("secureLink")
    assert link, f"no secureLink in merchant detail: {detail}"
    token = link.split("#", 1)[1]
    player = env.client()
    r = await player.post("/api/secure-payments/activate", json={"token": token})
    assert r.status_code == 200, r.text
    return SimpleNamespace(player=player, csrf=r.json()["csrfToken"], token=token)


def _assert_no_secrets(payload, where):
    blob = str(payload)
    for s in SECRETS:
        assert s not in blob, f"leaked {s!r} in {where}"


# ═══ Assignment issues a link and diverts bank details off the row ════════════════════════════════
@pytest.mark.asyncio
# BANK is intentionally omitted: production retired "Bank Transfer" for NEW deposit requests (the
# create endpoint rejects it); BANK stays in the service's ELIGIBLE_DEPOSIT_TYPES only so pre-existing
# BANK rows are still delivered/redacted. The creatable eligible types are UPI/IMPS/NEFT/RTGS.
@pytest.mark.parametrize("method", ["IMPS", "UPI", "NEFT", "RTGS"])
async def test_assignment_generates_link_for_eligible_deposit(env, method):
    req = await _create(env, method)
    r = await _assign(env, req)
    assert r.status_code == 200, r.text
    tx = await _db_tx(env, req)
    assert tx.status == TxStatus.ACCOUNT_SUBMITTED
    assert tx.secure_delivery_at is not None, "secure delivery was not recorded on the deposit"
    # Bank details must live on the session, NOT on the transaction row.
    assert not tx.admin_bank_details and not tx.admin_bank_image
    s = await _db_session(env, req)
    assert s is not None and s.status == svc.ACTIVE and s.account_ref == "ACC1"


@pytest.mark.asyncio
async def test_merchant_sees_link_but_never_bank_details(env):
    req = await _create(env, "IMPS")
    assert (await _assign(env, req)).status_code == 200
    detail = await _merchant_detail(env, req)
    assert detail["secureDelivery"] is True and detail["secureLink"]
    _assert_no_secrets(detail, "merchant detail after assignment")


@pytest.mark.asyncio
async def test_legacy_bank_row_is_delivered_and_redacted(env):
    """A new Bank Transfer deposit is retired, but a PRE-EXISTING BANK row must still be delivered as
    a secure link (that is why BANK stays in ELIGIBLE_DEPOSIT_TYPES) and redacted to the merchant.
    Simulate a legacy row by flipping an IMPS deposit's type to the retired BANK value in the DB."""
    req = await _create(env, "IMPS")
    async with env.Session() as db:
        tx = (await db.execute(select(Transaction).where(Transaction.id == req.tx_id))).scalar_one()
        tx.deposit_type = "BANK"
        await db.commit()
    assert (await _assign(env, req)).status_code == 200
    tx = await _db_tx(env, req)
    assert tx.status == TxStatus.ACCOUNT_SUBMITTED and tx.secure_delivery_at is not None
    assert not tx.admin_bank_details and not tx.admin_bank_image
    detail = await _merchant_detail(env, req)
    assert detail["secureDelivery"] is True and detail["secureLink"]
    _assert_no_secrets(detail, "legacy BANK merchant detail")


# ═══ Player pays, Admin marks deposited ═══════════════════════════════════════════════════════════
@pytest.mark.asyncio
async def test_player_pays_then_admin_marks_deposited(env):
    req = await _create(env, "IMPS")
    assert (await _assign(env, req)).status_code == 200
    opened = await _link_and_open(env, req)
    # Player is shown the Admin-selected account's details.
    det = await opened.player.post("/api/secure-payments/details", json={"token": opened.token})
    assert det.status_code == 200, det.text
    assert det.json()["accountNumber"] == ACC["account_number"]
    # Player submits proof → deposit moves to the Admin's final-approval state.
    pay = await opened.player.post("/api/secure-payments/submit-proof",
                                   json={"token": opened.token, "utr": UTR, "proof": PNG},
                                   headers={"X-CSRF-Token": opened.csrf})
    assert pay.status_code == 200, pay.text
    assert (await _db_tx(env, req)).status == TxStatus.SLIP_SUBMITTED
    assert (await _db_session(env, req)).status == svc.PROOF_SUBMITTED
    # Admin marks deposited.
    done = await env.admin.post(f"/api/transactions/{req.txn}/done")
    assert done.status_code == 200, done.text
    assert (await _db_tx(env, req)).status == TxStatus.DEPOSITED
    assert (await _db_session(env, req)).status == svc.COMPLETED


# ═══ Admin secure-link record (the data feed behind AdminSecureLinkPanel) ═════════════════════════
@pytest.mark.asyncio
async def test_admin_secure_link_record(env):
    """GET /api/transactions/{id}/secure-link returns the admin panel's record: link status, the
    shareable URL, the receiving-account snapshot, and revoke/reissue eligibility."""
    req = await _create(env, "IMPS")
    assert (await _assign(env, req)).status_code == 200
    r = await env.admin.get(f"/api/transactions/{req.txn}/secure-link")
    assert r.status_code == 200, r.text
    rec = r.json()
    assert rec["status"] == svc.ACTIVE
    assert rec["link"] and "/pay#" in rec["link"]
    assert rec["canRevoke"] is True and rec["canReissue"] is True
    s = rec["session"]
    assert s and s["accountRef"] == "ACC1"
    assert s["bankDetails"]["accountNumber"] == ACC["account_number"]
    assert not s.get("utr")        # player has not paid yet


@pytest.mark.asyncio
async def test_admin_secure_record_exposes_proof_after_submit(env):
    """Once the player submits, the admin record carries the UTR and proof list, and the link can no
    longer be revoked or reissued (the admin approves or rejects instead)."""
    req = await _create(env, "IMPS")
    assert (await _assign(env, req)).status_code == 200
    opened = await _link_and_open(env, req)
    assert (await opened.player.post("/api/secure-payments/submit-proof",
            json={"token": opened.token, "utr": UTR, "proof": PNG},
            headers={"X-CSRF-Token": opened.csrf})).status_code == 200
    rec = (await env.admin.get(f"/api/transactions/{req.txn}/secure-link")).json()
    assert rec["status"] == svc.PROOF_SUBMITTED
    assert rec["canRevoke"] is False and rec["canReissue"] is False and rec["reissueNote"]
    s = rec["session"]
    assert s["utr"] == UTR
    assert isinstance(s["proofs"], list)


@pytest.mark.asyncio
async def test_merchant_cannot_read_secure_record(env):
    """The secure record (UTR, proof images, account snapshot) is admin-only."""
    req = await _create(env, "IMPS")
    assert (await _assign(env, req)).status_code == 200
    r = await env.merchant.get(f"/api/transactions/{req.txn}/secure-link")
    assert r.status_code in (401, 403), r.text


# ═══ Admin reject / flag, merchant cancel, admin revoke ═══════════════════════════════════════════
@pytest.mark.asyncio
async def test_admin_reject_rejects_the_session(env):
    req = await _create(env, "IMPS")
    assert (await _assign(env, req)).status_code == 200
    r = await env.admin.post(f"/api/transactions/{req.txn}/reject", json={"reason": "payer name mismatch"})
    assert r.status_code == 200, r.text
    assert (await _db_tx(env, req)).status == TxStatus.REJECTED
    assert (await _db_session(env, req)).status in (svc.REJECTED, svc.REVOKED)


@pytest.mark.asyncio
async def test_merchant_cancel_invalidates_link(env):
    req = await _create(env, "IMPS")
    assert (await _assign(env, req)).status_code == 200
    r = await env.merchant.post(f"/api/transactions/{req.txn}/cancel", json={"reason": "player left"})
    assert r.status_code == 200, r.text
    assert (await _db_session(env, req)).status == svc.REVOKED


@pytest.mark.asyncio
async def test_admin_revoke_route(env):
    req = await _create(env, "IMPS")
    assert (await _assign(env, req)).status_code == 200
    r = await env.admin.post(f"/api/transactions/{req.txn}/secure-link/revoke",
                             json={"reason": "reissue to a different account"})
    assert r.status_code == 200, r.text
    assert (await _db_session(env, req)).status == svc.REVOKED


# ═══ Redaction survives terminal states (security requirement) ═══════════════════════════════════
@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["rejected", "cancelled", "revoked"])
async def test_redaction_survives_terminal_states(env, how):
    req = await _create(env, "IMPS")
    assert (await _assign(env, req)).status_code == 200
    if how == "rejected":
        r = await env.admin.post(f"/api/transactions/{req.txn}/reject", json={"reason": "payer mismatch"})
    elif how == "cancelled":
        r = await env.merchant.post(f"/api/transactions/{req.txn}/cancel", json={"reason": "player left"})
    else:  # revoked
        r = await env.admin.post(f"/api/transactions/{req.txn}/secure-link/revoke", json={"reason": "reissue"})
    assert r.status_code == 200, r.text
    # The permanent delivery marker keeps the row redacted for the owner merchant whatever the link's
    # state now is: no receiving account / UTR / proof, and the link is withheld once not usable.
    detail = await _merchant_detail(env, req)
    assert detail["secureDelivery"] is True
    assert detail.get("adminRef") is None and detail.get("adminBankDetails") is None
    _assert_no_secrets(detail, f"merchant detail after {how}")


# ═══ Ordinary (non-eligible) deposits are untouched ══════════════════════════════════════════════
@pytest.mark.asyncio
async def test_cash_deposit_is_not_secure(env):
    """A CASH deposit is not in ELIGIBLE_DEPOSIT_TYPES, so assignment must not make it secure."""
    req = await _create(env, "CASH")
    tx = await _db_tx(env, req)
    assert not svc.is_eligible(tx)
    assert (await _db_session(env, req)) is None


@pytest.mark.asyncio
async def test_feature_disabled_keeps_eligible_deposit_ordinary(env, monkeypatch):
    """With SECURE_LINKS_ENABLED off, even an eligible IMPS deposit takes the ORDINARY assignment
    path: the account is written to the row and no secure link/session is created."""
    monkeypatch.setattr(settings, "SECURE_LINKS_ENABLED", False)
    req = await _create(env, "IMPS")
    # With the feature off this is the ORDINARY account-send (bank details written to the row), the
    # exact payload the admin UI posts on the non-secure path.
    r = await env.admin.post(f"/api/transactions/{req.txn}/account-submit",
                             json={"adminRef": "ACC1", "adminBankDetails": "HDFC Bank — receiving account"})
    assert r.status_code == 200, r.text
    tx = await _db_tx(env, req)
    assert tx.status == TxStatus.ACCOUNT_SUBMITTED
    assert tx.secure_delivery_at is None          # not delivered by secure link
    assert tx.admin_ref == "ACC1"                 # ordinary assignment wrote the account on the row
    assert tx.admin_bank_details                  # bank details live on the row, not a secure session
    assert (await _db_session(env, req)) is None   # no secure session exists


# ═══ Review 1 — Flag High Risk semantics ═════════════════════════════════════════════════════════
# Production /flag-risk REJECTS the deposit (status→REJECTED, high_risk=True); it does not leave it
# pending. The secure branch must therefore CLOSE the session (reject proof / revoke link) rather than
# leave it usable — and must still let the member be flagged HIGH RISK when the deposit is already
# closed, exactly as production does, while refusing to re-reject money that has already settled.
@pytest.mark.asyncio
async def test_flag_risk_rejects_the_secure_session(env):
    req = await _create(env, "IMPS")
    assert (await _assign(env, req)).status_code == 200
    r = await env.admin.post(f"/api/transactions/{req.txn}/flag-risk",
                             json={"reason": "payment not received after re-upload"})
    assert r.status_code == 200, r.text
    tx = await _db_tx(env, req)
    assert tx.status == TxStatus.REJECTED and tx.high_risk is True
    assert (await _db_session(env, req)).status in (svc.REJECTED, svc.REVOKED)
    # Redaction still holds after the flag.
    detail = await _merchant_detail(env, req)
    assert detail["secureDelivery"] is True and detail.get("secureLink") is None
    _assert_no_secrets(detail, "merchant detail after flag-risk")


@pytest.mark.asyncio
async def test_flag_risk_after_reject_still_flags_member(env):
    """Production flag-risk is unguarded: it flags the member even on an already-rejected deposit. The
    secure service refuses to transition an already-finalised session (409 "terminal"); flag-risk must
    swallow that and still set the HIGH RISK flag, preserving the production business semantics."""
    req = await _create(env, "IMPS")
    assert (await _assign(env, req)).status_code == 200
    assert (await env.admin.post(f"/api/transactions/{req.txn}/reject",
                                 json={"reason": "first rejection"})).status_code == 200
    r = await env.admin.post(f"/api/transactions/{req.txn}/flag-risk",
                             json={"reason": "repeat offender"})
    assert r.status_code == 200, r.text
    tx = await _db_tx(env, req)
    assert tx.high_risk is True and tx.status == TxStatus.REJECTED


@pytest.mark.asyncio
async def test_flag_risk_refused_after_money_settled(env):
    """Secure-specific safety stop: a deposit whose money has settled through the link (DEPOSITED)
    cannot be re-rejected by flagging. Production leaves this unguarded; for secure money it is a
    deliberate divergence, so the deposit stays DEPOSITED and the flag is refused."""
    req = await _create(env, "IMPS")
    assert (await _assign(env, req)).status_code == 200
    opened = await _link_and_open(env, req)
    assert (await opened.player.post("/api/secure-payments/submit-proof",
            json={"token": opened.token, "utr": UTR, "proof": PNG},
            headers={"X-CSRF-Token": opened.csrf})).status_code == 200
    assert (await env.admin.post(f"/api/transactions/{req.txn}/done")).status_code == 200
    r = await env.admin.post(f"/api/transactions/{req.txn}/flag-risk", json={"reason": "too late"})
    assert r.status_code == 409, r.text
    tx = await _db_tx(env, req)
    assert tx.status == TxStatus.DEPOSITED and not tx.high_risk


# ═══ Review 2 — Reissue lifecycle ════════════════════════════════════════════════════════════════
# There is no separate reissue endpoint: an Admin reissues by sending the account again. Re-sending
# the SAME account is idempotent (not a reissue); sending a DIFFERENT account revokes the old link and
# issues a fresh one bound to the new account's immutable snapshot. The merchant only ever sees the
# newest usable link, and every superseded token is dead.
@pytest.mark.asyncio
async def test_same_account_reassign_is_idempotent(env):
    req = await _create(env, "IMPS")
    assert (await _assign(env, req, "ACC1")).status_code == 200
    first = await _db_session(env, req)
    link1 = (await _merchant_detail(env, req))["secureLink"]
    # Re-send the SAME account: must NOT mint a new link (returning the live link is not a reissue).
    assert (await _assign(env, req, "ACC1")).status_code == 200
    sessions = await _all_sessions(env, req)
    assert len(sessions) == 1, "a retried same-account assignment must not create a second session"
    assert sessions[0].id == first.id and sessions[0].status == svc.ACTIVE
    assert (await _merchant_detail(env, req))["secureLink"] == link1


@pytest.mark.asyncio
async def test_reissue_to_new_account_invalidates_old_link(env):
    req = await _create(env, "IMPS")
    assert (await _assign(env, req, "ACC1")).status_code == 200
    old = await _link_and_open(env, req)            # activate + bind the ACC1 link
    # Reissue to ACC2 via the same Admin account-send path.
    assert (await _assign(env, req, "ACC2")).status_code == 200
    # The old token is dead — it can no longer be activated.
    r = await old.player.post("/api/secure-payments/activate", json={"token": old.token})
    assert r.status_code == 409, r.text
    # The merchant sees ONLY the new link (a different token), and still no bank secrets.
    detail = await _merchant_detail(env, req)
    assert detail["secureLink"] and detail["secureLink"].split("#", 1)[1] != old.token
    _assert_no_secrets(detail, "merchant detail after reissue to ACC2")
    # Old session revoked; the newest carries ACC2's immutable snapshot.
    sessions = await _all_sessions(env, req)
    assert len(sessions) == 2
    assert sessions[0].status == svc.REVOKED and sessions[0].account_ref == "ACC1"
    newest = sessions[-1]
    assert newest.status == svc.ACTIVE and newest.account_ref == "ACC2"
    assert json.loads(newest.account_snapshot)["accountNumber"] == ACC2["account_number"]
    # A player opening the NEW link is shown ACC2, never the superseded ACC1.
    new_open = await _link_and_open(env, req)
    det = await new_open.player.post("/api/secure-payments/details", json={"token": new_open.token})
    assert det.status_code == 200, det.text
    assert det.json()["accountNumber"] == ACC2["account_number"]
    assert det.json()["accountNumber"] != ACC["account_number"]


@pytest.mark.asyncio
async def test_revoke_then_reissue(env):
    req = await _create(env, "IMPS")
    assert (await _assign(env, req, "ACC1")).status_code == 200
    old = await _link_and_open(env, req)
    assert (await env.admin.post(f"/api/transactions/{req.txn}/secure-link/revoke",
                                 json={"reason": "wrong account"})).status_code == 200
    # Revoked link is dead, and the deposit is still assignable, so a fresh send reissues to ACC2.
    assert (await old.player.post("/api/secure-payments/activate",
                                  json={"token": old.token})).status_code == 409
    assert (await _assign(env, req, "ACC2")).status_code == 200
    newest = await _db_session(env, req)
    assert newest.status == svc.ACTIVE and newest.account_ref == "ACC2"
    # The original token is still dead after the reissue.
    assert (await old.player.post("/api/secure-payments/activate",
                                  json={"token": old.token})).status_code == 409


# ═══ Review 3 — Final backend security (reports, lists, expiry, atomicity, one-live-session) ═══════
@pytest.mark.asyncio
async def test_merchant_reports_redacts_secure_approver(env):
    """/reports is merchant-facing. A secure deposit's row must not name the admin approver (the five
    SECURE_HIDDEN_FIELDS the detail/list serializer hides); /admin-reports keeps the full view."""
    req = await _create(env, "IMPS")
    assert (await _assign(env, req)).status_code == 200     # sets approved_by = "Priya Nair"
    rep = await env.merchant.get("/api/transactions/reports")
    assert rep.status_code == 200, rep.text
    row = next(r for r in rep.json()["transactions"] if r["ref"] == req.ref)
    for k in ("approvedBy", "processedBy", "approverRole", "approverUsername", "approverFullName"):
        assert row.get(k) is None, f"{k!r} leaked to merchant Reports on a secure deposit"
    _assert_no_secrets(rep.json(), "merchant reports")
    # Admin report over the same deposit still names the approver.
    arep = await env.admin.get("/api/transactions/admin-reports")
    assert arep.status_code == 200, arep.text
    arow = next(r for r in arep.json()["transactions"] if r["ref"] == req.ref)
    assert arow.get("approvedBy") == "Priya Nair"


@pytest.mark.asyncio
async def test_mine_members_hides_secure_but_shows_ordinary_role(env):
    """The merchant member-group list carries latestApproverRole. On a secure deposit that role is a
    hidden field and must read null; on an ordinary deposit it is shown exactly as before."""
    sreq = await _create(env, "IMPS", member="secmember")
    assert (await _assign(env, sreq)).status_code == 200
    oreq = await _create(env, "CASH", member="ordmember")
    async with env.Session() as db:
        for rq in (sreq, oreq):
            tx = (await db.execute(select(Transaction).where(Transaction.id == rq.tx_id))).scalar_one()
            tx.approver_role = "MANAGER"
        await db.commit()
    items = (await env.merchant.get("/api/transactions/mine/members")).json()["items"]
    sec = next(g for g in items if g["membershipId"] == "SECMEMBER")
    ordm = next(g for g in items if g["membershipId"] == "ORDMEMBER")
    assert sec["latestApproverRole"] is None, "secure approver role leaked to the member list"
    assert ordm["latestApproverRole"] == "MANAGER", "ordinary approver role must still be shown"


@pytest.mark.asyncio
async def test_redaction_survives_expiry(env):
    """Terminal-state coverage beyond reject/cancel/revoke: an EXPIRED link stays redacted and the
    link itself is withheld from the merchant."""
    req = await _create(env, "IMPS")
    assert (await _assign(env, req)).status_code == 200
    async with env.Session() as db:
        s = (await db.execute(select(SecurePaymentSession)
             .where(SecurePaymentSession.transaction_id == req.tx_id))).scalar_one()
        s.status = svc.EXPIRED
        await db.commit()
    detail = await _merchant_detail(env, req)
    assert detail["secureDelivery"] is True
    assert detail.get("secureLink") is None
    assert detail.get("adminRef") is None and detail.get("adminBankDetails") is None
    _assert_no_secrets(detail, "merchant detail after expiry")


@pytest.mark.asyncio
async def test_assignment_to_unknown_account_is_atomic(env):
    """Issuance validates (prepare) before it writes (deliver): assigning a non-existent account must
    fail with nothing left behind — the deposit stays ACCOUNT_REQUESTED and no session is created."""
    req = await _create(env, "IMPS")
    r = await _assign(env, req, account="DOESNOTEXIST")
    assert r.status_code == 409, r.text
    tx = await _db_tx(env, req)
    assert tx.status == TxStatus.ACCOUNT_REQUESTED and tx.secure_delivery_at is None
    assert not tx.admin_ref
    assert (await _db_session(env, req)) is None


@pytest.mark.asyncio
async def test_issuance_failure_rolls_back_assignment(env, monkeypatch):
    """Even when delivery fails AFTER prepare, the whole assignment rolls back: the request's db
    session commits on success / rolls back on error, so a half-written assignment is impossible."""
    req = await _create(env, "IMPS")

    async def boom(*a, **k):
        raise svc.SecureLinkError(409, "boom", "issuance blew up")

    monkeypatch.setattr(txr.securepay, "deliver", boom)
    r = await _assign(env, req)
    assert r.status_code == 409, r.text
    tx = await _db_tx(env, req)
    assert tx.status == TxStatus.ACCOUNT_REQUESTED and tx.secure_delivery_at is None
    assert (await _db_session(env, req)) is None


@pytest.mark.asyncio
async def test_db_rejects_a_second_live_session(env):
    """The DB backstop behind the row locks: the partial unique index uq_secure_session_live forbids
    two live (ACTIVE / PROOF_SUBMITTED) sessions for one deposit, so a lost race cannot duplicate a
    live link even if the service lock were bypassed."""
    req = await _create(env, "IMPS")
    assert (await _assign(env, req)).status_code == 200
    live = await _db_session(env, req)
    assert live.status == svc.ACTIVE
    async with env.Session() as db:
        dup = SecurePaymentSession(
            transaction_id=live.transaction_id, merchant_id=live.merchant_id,
            player_reference=live.player_reference, amount=live.amount,
            account_ref=live.account_ref, account_snapshot=live.account_snapshot,
            token_hash="a-different-hash", link_token="a-different-sealed-token",
            status=svc.ACTIVE, opening_count=0, max_openings=live.max_openings,
            created_at=live.created_at, expires_at=live.expires_at,
        )
        db.add(dup)
        with pytest.raises(IntegrityError):
            await db.flush()


# ═══ M1: Proof count limit ════════════════════════════════════════════════════════════════════════
@pytest.mark.asyncio
async def test_proof_count_limit_accepts_10(env):
    """M1: submit_proof accepts exactly 10 proof files."""
    req = await _create(env, "IMPS")
    assert (await _assign(env, req)).status_code == 200
    p = await _link_and_open(env, req)
    ten = [PNG] * 10
    r = await p.player.post("/api/secure-payments/submit-proof",
                            json={"token": p.token, "utr": UTR, "proofs": ten},
                            headers={"X-CSRF-Token": p.csrf})
    assert r.status_code == 200, r.text
    s = await _db_session(env, req)
    stored = json.loads(s.submitted_proofs) if s.submitted_proofs else []
    assert len(stored) == 10


@pytest.mark.asyncio
async def test_proof_count_limit_rejects_11(env):
    """M1: submit_proof rejects 11 proof files and leaves the session untouched."""
    req = await _create(env, "IMPS")
    assert (await _assign(env, req)).status_code == 200
    p = await _link_and_open(env, req)
    eleven = [PNG] * 11
    r = await p.player.post("/api/secure-payments/submit-proof",
                            json={"token": p.token, "utr": UTR, "proofs": eleven},
                            headers={"X-CSRF-Token": p.csrf})
    assert r.status_code == 400, r.text
    assert "maximum" in r.text.lower() or "too many" in r.text.lower()
    s = await _db_session(env, req)
    assert s.status == svc.ACTIVE, "session should stay ACTIVE after a rejected submission"


# ═══ L1: Admin detail audit event ═════════════════════════════════════════════════════════════════
@pytest.mark.asyncio
async def test_admin_detail_records_audit_event(env):
    """L1: opening the admin detail endpoint records a SECURE_RECORD_ACCESSED audit row."""
    from app.models.models import AuditLog
    req = await _create(env, "IMPS")
    assert (await _assign(env, req)).status_code == 200
    s = await _db_session(env, req)
    r = await env.admin.get(f"/api/admin/secure-payments/{s.id}")
    assert r.status_code == 200, r.text
    async with env.Session() as db:
        row = (await db.execute(
            select(AuditLog)
            .where(AuditLog.action_type == "SECURE_RECORD_ACCESSED")
            .where(AuditLog.entity_id == str(s.id))
        )).scalar_one_or_none()
        assert row is not None, "audit row for SECURE_RECORD_ACCESSED not found"
        assert row.user_id == 1, "audit should record the admin's user id"
        assert row.entity_type == "secure_link"
        assert f"session={s.id}" in (row.new_value or "")
        assert f"tx={s.transaction_id}" in (row.new_value or "")
        blob = str(row.new_value or "") + str(row.old_value or "") + str(row.reason or "")
        for secret in SECRETS:
            assert secret not in blob, f"audit row leaked {secret!r}"


@pytest.mark.asyncio
async def test_admin_detail_requires_admin_role(env):
    """L1+L3: a merchant cannot access the admin detail endpoint."""
    req = await _create(env, "IMPS")
    assert (await _assign(env, req)).status_code == 200
    s = await _db_session(env, req)
    r = await env.merchant.get(f"/api/admin/secure-payments/{s.id}")
    assert r.status_code == 403


@pytest.mark.asyncio
async def test_admin_detail_returns_404_when_disabled(env, monkeypatch):
    """L3: require_enabled() raises 404 when SECURE_LINKS_ENABLED=False."""
    monkeypatch.setattr(settings, "SECURE_LINKS_ENABLED", False)
    r = await env.admin.get("/api/admin/secure-payments/1")
    assert r.status_code == 404
