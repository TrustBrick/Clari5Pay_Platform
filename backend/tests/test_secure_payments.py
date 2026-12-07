"""Secure Payment Links as automatic bank-details distribution for ordinary Bank/UPI deposits.

These drive the real FastAPI app over HTTP (ASGI), with a ``get_db`` that behaves exactly like the
application's: one session per request, ``autoflush=False``, COMMIT on success and ROLLBACK on any
exception. Every assertion about persistence reads through a NEW session.

The database is SQLite, which ignores ``FOR UPDATE``, unless SECURE_PG_DSN points at a throwaway
PostgreSQL; row-lock concurrency is proven in ``test_secure_payments_pg.py``.

NO PRODUCTION REFERENCE IDS ARE CONSUMED — `_next_ref` is patched to a counter.
"""
from __future__ import annotations

import base64
import json
import os
from datetime import date, datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest
import pytest_asyncio
from cryptography.fernet import Fernet
from fastapi import HTTPException
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

import main
from app.api.routes import agent_assignment
from app.api.routes import transactions as txr
from app.core import ratelimit
from app.core import secure_links as sl
from app.core.config import settings
from app.core.security import create_access_token
from app.db.session import Base, get_db
# The 14-day archive subsystem is present on the UAT lineage but NOT on the production baseline
# (343af8ca). Guard the imports so this suite collects on the prod candidate; tests that genuinely
# need the archive are then skipped at runtime rather than failing collection.
try:
    from app.core import archive_storage  # type: ignore
    from app.models.archive_models import ArchiveBase, ArchivedFile  # type: ignore
    HAS_ARCHIVE = True
except ImportError:
    archive_storage = None  # type: ignore
    ArchiveBase = None  # type: ignore
    ArchivedFile = None  # type: ignore
    HAS_ARCHIVE = False
from app.models.models import (
    AccountMaster, AccountType, AdminUpi, Notification, SecurePaymentAccess, SecurePaymentSession,
    Transaction, TxStatus, TxType, User, UserRole,
)
# The automatic-deposit-allocation subsystem is demo-only and absent on the production baseline.
# Guard the import so this suite collects; tests that require allocation / retry-allocation skip
# at runtime rather than failing collection.
try:
    from app.services import automation_mode  # type: ignore
    HAS_AUTOMATION = True
except ImportError:
    automation_mode = None  # type: ignore
    HAS_AUTOMATION = False

PNG = "data:image/png;base64," + base64.b64encode(b"player-screenshot-bytes").decode()
UTR = "UTR998877665544"
BASE = "https://pay.test"
CHROME = {"user-agent": "Mozilla/5.0 Chrome"}
REMARK = "bank statement shows a different payer"

ACCOUNTS = {
    "ACC1": dict(account_number="990011223344556", ifsc_code="HDFC0001234", bank_name="HDFC Bank",
                 account_name="Northwind Receivers"),
    "ACC2": dict(account_number="880099887766554", ifsc_code="UTIB0004321", bank_name="Axis Bank",
                 account_name="Southgate Collections"),
}
UPI_ID = "northwind.recv@hdfcbank"
# Nothing here may ever appear in anything a merchant-side user can read.
SECRETS = [v for a in ACCOUNTS.values() for v in a.values()] + [
    "ACC1", "ACC2", UPI_ID, UTR, PNG.split(",", 1)[1], REMARK]


# ── Harness ────────────────────────────────────────────────────────────────────────────────────
@pytest_asyncio.fixture
async def env(tmp_path, monkeypatch):
    # SECURE_PG_DSN (a THROWAWAY database) runs this whole suite on PostgreSQL instead of SQLite.
    dsn = os.environ.get("SECURE_PG_DSN")
    engine = create_async_engine(dsn or f"sqlite+aiosqlite:///{(tmp_path / 'sp.db').as_posix()}")
    async with engine.begin() as conn:
        if dsn:
            await conn.execute(text("DROP SCHEMA public CASCADE"))
            await conn.execute(text("CREATE SCHEMA public"))
        await conn.run_sync(Base.metadata.create_all)
    Session = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False,
                                 autoflush=False)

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

    automation = {"on": False}

    async def automation_enabled(_db):
        return automation["on"]

    monkeypatch.setattr(txr, "_next_ref", fake_next_ref)
    monkeypatch.setattr(ratelimit, "_allow", unlimited)
    if HAS_AUTOMATION:
        monkeypatch.setattr(automation_mode, "is_enabled", automation_enabled)
    monkeypatch.setattr(settings, "SECURE_LINKS_ENABLED", True)
    monkeypatch.setattr(settings, "MERCHANT_BANK_REDACTION", False)   # redaction must not need it
    monkeypatch.setattr(settings, "SECURE_LINK_BASE_URL", BASE)
    monkeypatch.setattr(settings, "SECURE_LINK_ENC_KEY", Fernet.generate_key().decode())
    main.app.dependency_overrides[get_db] = _get_db

    async with Session() as db:
        def user(uid, name, role, **kw):
            return User(id=uid, username=f"u{uid}", name=name, role=role, hashed_password="x",
                        email=f"u{uid}@test.local", active=True, **kw)
        db.add_all([
            user(1, "Priya Nair", UserRole.ADMIN),
            user(7, "BELLAGIO", UserRole.MERCHANT, merchant_role="DEO", pay_in="DEP"),
            user(8, "BELLAGIO", UserRole.MERCHANT, merchant_role="SUPERVISOR"),
            user(9, "BELLAGIO", UserRole.MERCHANT, merchant_role="DEO", pay_in="DEP"),
            user(10, "BELLAGIO", UserRole.MERCHANT, merchant_role="MANAGER"),
            user(20, "OTHERCO", UserRole.MERCHANT, merchant_role="DEO", pay_in="DEP"),
            user(30, "Root", UserRole.SUPER_ADMIN),
        ])
        for ref, fields in ACCOUNTS.items():
            # bank_daily_credit_limit / bank_daily_debit_limit are the cumulative-daily columns
            # added on the demo lineage; strip them when the production AccountMaster lacks them.
            acct_kw = dict(
                reference_number=ref, branch="Mumbai", account_type=AccountType.CURRENT,
                status="ACTIVE", created_date=date.today(), created_time="10:00:00",
                highest_credit=500000.0, highest_debit=50000.0,
                bank_daily_credit_limit=500000.0, bank_daily_debit_limit=50000.0,
                cdm_daily_limit=500000.0, **fields)
            acct_kw = {k: v for k, v in acct_kw.items() if hasattr(AccountMaster, k)}
            db.add(AccountMaster(**acct_kw))
        await db.commit()

    clients: list[httpx.AsyncClient] = []

    def client(uid: int | None = None, agent: dict | None = None) -> httpx.AsyncClient:
        headers = dict(agent or CHROME)
        if uid is not None:
            headers["Authorization"] = f"Bearer {create_access_token({'sub': str(uid)})}"
        c = httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app),
                              base_url="https://api.test", headers=headers)
        clients.append(c)
        return c

    yield SimpleNamespace(
        Session=Session, client=client, automation=automation, admin=client(1),
        merchant=client(7), supervisor=client(8), colleague=client(9), manager=client(10),
        stranger=client(20), root=client(30))

    for c in clients:
        await c.aclose()
    main.app.dependency_overrides.pop(get_db, None)
    await engine.dispose()


# ── Flow helpers ───────────────────────────────────────────────────────────────────────────────
def _body(method="IMPS", amount=5000.0, member="player123", **extra):
    body = {"amount": amount, "depositType": method, "memberId": member,
            "memberName": "Ravi Kumar", "accountType": "CURRENT"}
    if method == "UPI":
        body["senderUpiId"] = "ravi.sender@okaxis"
    else:
        body.update(accountNumber="111122223333", ifsc="ICIC0000111", bankName="ICICI Bank",
                    accountHolder="Ravi Kumar")
    body.update(extra)
    return body


async def _create(env, method="IMPS", **kw):
    """The ORDINARY merchant Deposit Request."""
    r = await env.merchant.post("/api/transactions/deposit", json=_body(method, **kw))
    assert r.status_code == 200, r.text
    row = r.json()
    return SimpleNamespace(row=row, ref=row["ref"], txn=row["id"],
                           tx_id=int(row["id"].replace("TXN", "").lstrip("0")))


async def _assign(env, req, account="ACC1", **extra):
    return await env.admin.post(f"/api/transactions/{req.txn}/account-submit",
                                json={"adminRef": account, **extra})


async def _linked(env, method="IMPS", account="ACC1", **kw):
    """Normal request, then the Admin's normal account send."""
    req = await _create(env, method, **kw)
    r = await _assign(env, req, account)
    assert r.status_code == 200, r.text
    req.admin_row = r.json()
    return await _with_link(env, req)


async def _with_link(env, req):
    row = await _merchant_row(env, req)
    req.link = row["secureLink"]
    assert req.link, row
    req.token = req.link.split("#", 1)[1]
    return req


async def _merchant_row(env, req, client=None):
    r = await (client or env.merchant).get(f"/api/transactions/{req.txn}/detail")
    assert r.status_code == 200, r.text
    return r.json()


async def _open(env, req, player=None):
    player = player or env.client()
    r = await player.post("/api/secure-payments/activate", json={"token": req.token})
    assert r.status_code == 200, r.text
    req.player, req.csrf = player, r.json()["csrfToken"]
    return req


async def _pay(req, utr=UTR, proof=PNG, csrf=None):
    return await req.player.post(
        "/api/secure-payments/submit-proof", json={"token": req.token, "utr": utr, "proof": proof},
        headers={"X-CSRF-Token": req.csrf if csrf is None else csrf})


async def _paid(env, **kw):
    req = await _open(env, await _linked(env, **kw))
    r = await _pay(req)
    assert r.status_code == 200, r.text
    return req


async def _tx(env, req) -> Transaction:
    async with env.Session() as db:
        return await db.get(Transaction, req.tx_id)


async def _sessions(env, req) -> list[SecurePaymentSession]:
    async with env.Session() as db:
        return list((await db.execute(
            select(SecurePaymentSession).where(SecurePaymentSession.transaction_id == req.tx_id)
            .order_by(SecurePaymentSession.id))).scalars().all())


async def _events(env, event) -> list[SecurePaymentAccess]:
    async with env.Session() as db:
        return list((await db.execute(
            select(SecurePaymentAccess).where(SecurePaymentAccess.event_type == event))).scalars().all())


async def _notes(env, *uids) -> str:
    async with env.Session() as db:
        rows = (await db.execute(
            select(Notification).where(Notification.user_id.in_(uids)))).scalars().all()
    return "\n".join(n.message for n in rows)


async def _age(env, req, **fields):
    async with env.Session() as db:
        s = (await db.execute(
            select(SecurePaymentSession).where(SecurePaymentSession.transaction_id == req.tx_id)
            .order_by(SecurePaymentSession.id.desc()))).scalars().first()
        for k, v in fields.items():
            setattr(s, k, v)
        await db.commit()


def _scan(payload, where: str):
    """No secret anywhere in a merchant-side payload. The link itself is a random token, so it is
    removed before scanning."""
    def strip(v):
        if isinstance(v, dict):
            return {k: strip(x) for k, x in v.items() if k != "secureLink"}
        if isinstance(v, list):
            return [strip(x) for x in v]
        return v
    text = json.dumps(strip(payload), default=str)
    leaked = [s for s in SECRETS if s in text]
    assert not leaked, f"{where} leaked {leaked}"


async def _assert_merchant_blind(env, req):
    """Every merchant-side read of the deposit, as its creator, a colleague-Supervisor and a Manager."""
    reads = [
        (env.merchant, f"/api/transactions/{req.txn}/detail"),
        (env.merchant, f"/api/transactions/{req.txn}/audit"),
        (env.merchant, "/api/transactions/mine"),
        (env.merchant, "/api/transactions/mine/paged"),
        (env.merchant, "/api/transactions/mine/members"),
        (env.merchant, "/api/transactions/mine/member-transactions?member=PLAYER123"),
        (env.merchant, "/api/transactions/reports"),
        (env.supervisor, f"/api/transactions/{req.txn}/detail"),
        (env.supervisor, f"/api/transactions/{req.txn}/audit"),
        (env.supervisor, "/api/transactions/all"),
        (env.supervisor, "/api/transactions/all/paged"),
        (env.manager, f"/api/transactions/{req.txn}/detail"),
        (env.manager, "/api/transactions/all/paged"),
    ]
    for client, url in reads:
        r = await client.get(url)
        assert r.status_code == 200, f"{url}: {r.status_code} {r.text}"
        _scan(r.json(), url)
    detail = await _merchant_row(env, req)
    assert detail["secureDelivery"] is True
    for key in ("adminRef", "adminBankDetails", "adminUpiId", "adminBankImage", "allocationSnapshot",
                "adminProof", "adminUtr", "approvedBy", "processedBy", "rejectReason",
                "adminUsername", "accountDetailsImage"):
        assert detail.get(key) in (None, ""), f"{key}={detail.get(key)!r}"
    assert detail["hasAdminBankImage"] is False
    notes = await _notes(env, 7, 8, 9, 10)
    _scan(notes, "notifications")


# ═══ 1. The merchant's normal Bank/UPI request is unchanged ══════════════════════════════════════
@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["IMPS", "NEFT", "RTGS", "UPI"])
async def test_01_normal_request_is_unchanged(env, method):
    req = await _create(env, method)
    assert req.row["status"] == "ACCOUNT_REQUESTED" and req.row["depositType"] == method
    assert req.row["secureDelivery"] is False and req.row["secureLink"] is None
    assert await _sessions(env, req) == []
    assert (await _tx(env, req)).secure_delivery_at is None


@pytest.mark.asyncio
async def test_01_there_is_no_secure_deposit_type_or_merchant_creation_route(env):
    r = await env.merchant.post("/api/secure-payments/create",
                                json={"playerReference": "P", "amount": 10})
    assert r.status_code in (404, 405)
    assert (await env.merchant.get("/api/secure-payments/mine")).status_code in (404, 405)
    secure_routes = [(m, r.path) for r in main.app.routes
                     if r.path.startswith("/api/admin/secure-payments") for m in r.methods]
    assert secure_routes and all(m == "GET" for m, _ in secure_routes), secure_routes


# ═══ 2. Manual assignment on the normal screen generates one link ════════════════════════════════
@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["IMPS", "NEFT", "RTGS", "UPI", "BANK"])
async def test_02_manual_assignment_generates_one_link(env, method):
    if method == "BANK":                       # retired for new requests; existing rows still count
        req = await _create(env, "IMPS")
        async with env.Session() as db:
            (await db.get(Transaction, req.tx_id)).deposit_type = "BANK"
            await db.commit()
    else:
        req = await _create(env, method)
    r = await _assign(env, req)
    assert r.status_code == 200, r.text
    admin = r.json()
    assert admin["status"] == "ACCOUNT_SUBMITTED" and admin["adminRef"] == "ACC1"
    assert admin["secureStatus"] == "ACTIVE" and admin["secureLink"].startswith(f"{BASE}/pay#")
    sessions = await _sessions(env, req)
    assert [s.status for s in sessions] == ["ACTIVE"]
    assert (await _tx(env, req)).secure_delivery_at is not None


@pytest.mark.asyncio
async def test_02_repeating_the_same_send_creates_no_second_link(env):
    req = await _linked(env)
    again = await _assign(env, req)
    assert again.status_code == 200 and again.json()["secureLink"] == req.link
    assert len(await _sessions(env, req)) == 1


# ═══ 3. Automatic allocation generates one link ══════════════════════════════════════════════════
@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["IMPS", "UPI"])
@pytest.mark.skipif(not HAS_AUTOMATION,
                    reason="automatic deposit allocation is demo-only; absent on the production baseline")
async def test_03_automatic_allocation_generates_one_link(env, method):
    env.automation["on"] = True
    if method == "UPI":
        async with env.Session() as db:
            for ref in ACCOUNTS:
                db.add(AdminUpi(label=ref, upi_id=UPI_ID if ref == "ACC1" else "x." + ref + "@upi",
                                account_ref=ref, status="ACTIVE"))
            await db.commit()
    req = await _create(env, method)
    assert req.row["status"] == "ACCOUNT_SUBMITTED"
    assert req.row["secureStatus"] == "ACTIVE" and req.row["secureLink"].startswith(f"{BASE}/pay#")
    assert req.row["adminRef"] is None and req.row["approvedBy"] is None
    _scan(req.row, "create response")
    assert len(await _sessions(env, req)) == 1
    assert (await _tx(env, req)).admin_ref in ACCOUNTS
    await _assert_merchant_blind(env, req)


# ═══ 4. Override & Send ══════════════════════════════════════════════════════════════════════════
@pytest.mark.asyncio
async def test_04_override_and_send_generates_one_link(env):
    async with env.Session() as db:
        for a in (await db.execute(select(AccountMaster))).scalars():
            a.highest_credit = 100.0
        await db.commit()
    req = await _create(env)
    assert (await _assign(env, req)).status_code >= 400           # over the per-transaction limit
    assert await _sessions(env, req) == []
    for _ in range(2):                                             # double confirm
        r = await env.admin.post(f"/api/transactions/{req.txn}/override-account",
                                 json={"adminRef": "ACC1", "reason": "customer insists"})
        assert r.status_code == 200, r.text
        assert r.json()["secureStatus"] == "ACTIVE"
    assert len(await _sessions(env, req)) == 1
    await _assert_merchant_blind(env, req)


# ═══ 5 + 6. CDM and Card are untouched ═══════════════════════════════════════════════════════════
@pytest.mark.asyncio
async def test_05_cdm_flow_is_unchanged(env):
    req = await _create(env, "CDM")
    r = await _assign(env, req)
    assert r.status_code == 200, r.text
    assert r.json()["secureDelivery"] is False and r.json()["secureLink"] is None
    row = await _merchant_row(env, req)
    assert row["secureDelivery"] is False and row["adminRef"] == "ACC1"   # as before
    assert await _sessions(env, req) == [] and (await _tx(env, req)).secure_delivery_at is None
    slip = await env.merchant.post(f"/api/transactions/{req.txn}/slip",
                                   json={"merchantProof": PNG, "atmId": "ATM1", "txnNo": "T123"})
    assert slip.status_code == 200, slip.text


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["CREDIT_CARD", "DEBIT_CARD"])
async def test_06_card_flow_is_unchanged(env, method):
    env.automation["on"] = True
    req = await _create(env, method)
    assert req.row["status"] == "ACCOUNT_REQUESTED"
    r = await env.admin.post(f"/api/transactions/{req.txn}/account-submit",
                             json={"paymentLink": "https://gateway.example/pay/abc"})
    assert r.status_code == 200, r.text
    row = await _merchant_row(env, req)
    assert row["paymentLink"] == "https://gateway.example/pay/abc" and row["secureDelivery"] is False
    assert await _sessions(env, req) == []
    slip = await env.merchant.post(f"/api/transactions/{req.txn}/slip",
                                   json={"merchantProof": PNG, "merchantRef": "REF123456",
                                         "approverUserId": 8})
    assert slip.status_code == 200, slip.text


# ═══ 7. The player page ══════════════════════════════════════════════════════════════════════════
@pytest.mark.asyncio
@pytest.mark.parametrize("explicit", [True, False])
async def test_07_player_sees_account_and_upi_only_after_activation(env, explicit):
    async with env.Session() as db:
        db.add(AdminUpi(label="recv", upi_id=UPI_ID, account_ref="ACC1", status="ACTIVE"))
        await db.commit()
    req = await _create(env, "UPI")
    r = await _assign(env, req, "ACC1", **({"adminUpiId": UPI_ID} if explicit else {}))
    assert r.status_code == 200, r.text
    await _with_link(env, req)
    stranger = env.client()
    pre = await stranger.post("/api/secure-payments/validate", json={"token": req.token})
    assert pre.status_code == 200
    _scan(pre.json(), "validate")
    assert (await stranger.post("/api/secure-payments/details",
                                json={"token": req.token})).status_code == 403
    await _open(env, req)
    r = await req.player.post("/api/secure-payments/details", json={"token": req.token})
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
    d = r.json()
    a = ACCOUNTS["ACC1"]
    assert (d["accountNumber"], d["ifsc"], d["bankName"], d["accountName"]) == (
        a["account_number"], a["ifsc_code"], a["bank_name"], a["account_name"])
    assert d["upiId"] == UPI_ID and d["amount"] == 5000.0 and d["paymentMethod"] == "UPI"


# ═══ 8. The merchant receives the link ═══════════════════════════════════════════════════════════
@pytest.mark.asyncio
async def test_08_link_goes_to_the_creator_on_their_existing_history(env):
    req = await _linked(env)
    for url in ("/api/transactions/mine", "/api/transactions/mine/paged"):
        body = (await env.merchant.get(url)).json()
        rows = body["items"] if isinstance(body, dict) else body
        assert rows[0]["secureLink"] == req.link and rows[0]["secureStatus"] == "ACTIVE"
    for other in (env.supervisor, env.manager):            # oversight sees status, never the link
        row = await _merchant_row(env, req, other)
        assert row["secureLink"] is None and row["secureStatus"] == "ACTIVE"
    assert (await env.colleague.get(f"/api/transactions/{req.txn}/detail")).status_code == 403
    assert "secure payment link ready" in await _notes(env, 7)


# ═══ 9 + 10. Redaction, and it survives every ending ═════════════════════════════════════════════
@pytest.mark.asyncio
async def test_09_merchant_apis_never_carry_account_utr_or_proof(env):
    req = await _linked(env)
    await _assert_merchant_blind(env, req)
    await _open(env, req)
    assert (await _pay(req)).status_code == 200
    await _assert_merchant_blind(env, req)
    done = await env.admin.post(f"/api/transactions/{req.txn}/done",
                                json={"adminUtr": ACCOUNTS["ACC1"]["account_number"]})
    assert done.status_code == 200, done.text
    await _assert_merchant_blind(env, req)


ACCOUNT_IMAGE = "data:image/png;base64," + base64.b64encode(
    b"\x89PNG\r\n\x1a\n" + b"receiving-account-card" * 4).decode()


async def _upload_account_image(env, ref="ACC1"):
    r = await env.admin.put(f"/api/accounts/{ref}/account-details-image",
                            json={"image": ACCOUNT_IMAGE})
    assert r.status_code == 200, r.text


async def _assert_no_account_image(env, req):
    needle = ACCOUNT_IMAGE.split(",", 1)[1]
    for client, url in ((env.merchant, f"/api/transactions/{req.txn}/detail"),
                        (env.supervisor, f"/api/transactions/{req.txn}/detail"),
                        (env.manager, f"/api/transactions/{req.txn}/detail"),
                        (env.merchant, "/api/transactions/mine"),
                        (env.merchant, "/api/transactions/mine/paged"),
                        (env.merchant, "/api/transactions/reports")):
        r = await client.get(url)
        assert r.status_code == 200, f"{url}: {r.text}"
        assert needle not in r.text, f"{url} carried the account image"
    assert (await _merchant_row(env, req))["accountDetailsImage"] is None
    assert (await env.merchant.get("/api/accounts/ACC1/account-details-image")).status_code == 403


@pytest.mark.asyncio
async def test_09_control_an_ordinary_deposit_does_carry_the_account_image(env, monkeypatch):
    """Proves the withholding assertions below can fail: without secure delivery the image arrives."""
    monkeypatch.setattr(settings, "SECURE_LINKS_ENABLED", False)
    await _upload_account_image(env)
    req = await _create(env)
    assert (await _assign(env, req)).status_code == 200
    image = (await _merchant_row(env, req))["accountDetailsImage"]
    assert image["hasImage"] and image["image"] == ACCOUNT_IMAGE


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["linked", "expired", "revoked", "cancelled", "rejected", "flagged",
                                 "reissued", "deposited"])
async def test_09_uploaded_account_image_is_withheld(env, how):
    await _upload_account_image(env)
    await _upload_account_image(env, "ACC2")
    req = await _linked(env)
    await _assert_no_account_image(env, req)
    if how == "deposited":
        await _open(env, req)
        assert (await _pay(req)).status_code == 200
        assert (await env.admin.post(f"/api/transactions/{req.txn}/done")).status_code == 200
    elif how != "linked":
        await _end(env, req, how)
    await _assert_no_account_image(env, req)


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["admin_bank_image", "admin_proof", "admin_proofs"])
@pytest.mark.skipif(not HAS_ARCHIVE,
                    reason="archive subsystem is not present on the production baseline")
async def test_09_archived_admin_images_are_not_streamed_to_the_merchant(env, monkeypatch, field):
    async with env.Session.kw["bind"].begin() as conn:
        await conn.run_sync(ArchiveBase.metadata.create_all)
    req = await _linked(env)
    async with env.Session() as db:
        row = ArchivedFile(source_entity="transactions", source_id=req.tx_id, source_ref=req.ref,
                           merchant_id=7, field=field, object_key="uploads/x/card.png",
                           archive_status="VERIFIED")
        db.add(row)
        await db.commit()
        file_id = row.id
    monkeypatch.setattr(settings, "ARCHIVE_ENABLED", True)
    monkeypatch.setattr(archive_storage, "read", lambda key: b"receiving-account-card")
    url = f"/api/transactions/{req.txn}/attachment/{file_id}"
    for client in (env.merchant, env.supervisor, env.manager):
        assert (await client.get(url)).status_code == 404
    assert (await env.admin.get(url)).status_code == 200


async def _end(env, req, how):
    if how == "expired":
        await _age(env, req, expires_at=datetime.utcnow() - timedelta(seconds=1))
        assert (await env.admin.get("/api/admin/secure-payments")).status_code == 200
    elif how == "revoked":
        r = await env.admin.post(f"/api/transactions/{req.txn}/secure-link/revoke",
                                 json={"reason": REMARK})
        assert r.status_code == 200, r.text
    elif how == "cancelled":
        r = await env.merchant.post(f"/api/transactions/{req.txn}/cancel",
                                    json={"reason": "member left"})
        assert r.status_code == 200, r.text
        _scan(r.json(), "cancel response")
    elif how == "rejected":
        r = await env.admin.post(f"/api/transactions/{req.txn}/reject", json={"reason": REMARK})
        assert r.status_code == 200, r.text
    elif how == "flagged":
        r = await env.admin.post(f"/api/transactions/{req.txn}/flag-risk", json={"reason": REMARK})
        assert r.status_code == 200, r.text
    elif how == "reissued":
        r = await _assign(env, req, "ACC2")
        assert r.status_code == 200, r.text


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["expired", "revoked", "cancelled", "rejected", "flagged", "reissued"])
async def test_10_redaction_survives(env, how):
    req = await _linked(env)
    await _end(env, req, how)
    await _assert_merchant_blind(env, req)
    row = await _merchant_row(env, req)
    if how != "reissued":
        assert row["secureLink"] is None
        r = await env.client().post("/api/secure-payments/activate", json={"token": req.token})
        assert r.status_code in (403, 409), r.text
        _scan(r.json(), "dead link")


@pytest.mark.asyncio
async def test_10_redaction_survives_the_feature_being_switched_off(env, monkeypatch):
    req = await _linked(env)
    monkeypatch.setattr(settings, "SECURE_LINKS_ENABLED", False)
    await _assert_merchant_blind(env, req)
    assert (await _merchant_row(env, req))["secureLink"] is None
    r = await _assign(env, req, "ACC2")
    assert r.status_code == 409, r.text
    assert (await env.client().post("/api/secure-payments/validate",
                                    json={"token": req.token})).status_code == 404


@pytest.mark.asyncio
async def test_10_feature_off_leaves_the_ordinary_flow_alone(env, monkeypatch):
    monkeypatch.setattr(settings, "SECURE_LINKS_ENABLED", False)
    req = await _create(env)
    r = await _assign(env, req)
    assert r.status_code == 200 and r.json()["secureDelivery"] is False
    row = await _merchant_row(env, req)
    assert row["adminRef"] == "ACC1" and row["secureDelivery"] is False
    assert await _sessions(env, req) == []
    slip = await env.merchant.post(f"/api/transactions/{req.txn}/slip", json={"merchantProof": PNG})
    assert slip.status_code == 200, slip.text


# ═══ 11. The merchant cannot bypass with a normal slip ═══════════════════════════════════════════
def _mutating_routes():
    return sorted({r.path for r in main.app.routes
                   if r.path.startswith("/api/transactions/{tx_id}")
                   and set(r.methods) - {"GET", "HEAD"}})


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["unassigned", "linked", "expired"])
async def test_11_merchant_cannot_upload_a_slip(env, stage):
    if stage == "unassigned":
        req = await _create(env)
    else:
        req = await _linked(env)
        if stage == "expired":
            await _end(env, req, "expired")
    before = (await _tx(env, req)).status
    for url, body in (("slip", {"merchantProof": PNG}), ("slip", {"merchantRef": "REF123456"}),
                      ("proofs", {"proofs": [PNG]})):
        r = await env.merchant.post(f"/api/transactions/{req.txn}/{url}", json=body)
        assert r.status_code == 409, f"{url}: {r.status_code} {r.text}"
    tx = await _tx(env, req)
    assert tx.status == before and tx.merchant_ref is None


@pytest.mark.asyncio
async def test_11_every_other_mutation_is_closed_by_default(env):
    req = await _linked(env)
    open_routes = tuple(txr.SECURE_OPEN_ROUTES)
    closed = [p for p in _mutating_routes() if not p.endswith(open_routes)]
    assert len(closed) >= 12, closed
    for path in closed:
        url = path.replace("{tx_id}", req.txn)
        for client in (env.admin, env.root, env.merchant, env.supervisor):
            if client in (env.admin, env.root) and path.endswith(txr.SECURE_ADMIN_ROUTES):
                continue
            r = await client.post(url, json={})
            assert r.status_code == 409, f"{path}: {r.status_code} {r.text}"
    assert (await env.client().post(f"/api/transactions/{req.txn}/slip", json={})).status_code == 401
    tx = await _tx(env, req)
    assert tx.status == TxStatus.ACCOUNT_SUBMITTED


@pytest.mark.asyncio
async def test_11_agent_assignment_refuses_secure_rows(env):
    req = await _linked(env)
    async with env.Session() as db:
        actor = await db.get(User, 7)
        with pytest.raises(HTTPException) as e:
            await agent_assignment.assign_agent(req.ref, SimpleNamespace(), SimpleNamespace(),
                                                db, actor)
    assert e.value.status_code == 409


# ═══ 12. Player proof ════════════════════════════════════════════════════════════════════════════
@pytest.mark.asyncio
@pytest.mark.parametrize("utr", ["", "   ", "abc", "has space 123", "x" * 65, "<script>1234"])
async def test_12_bad_utr_is_refused(env, utr):
    req = await _open(env, await _linked(env))
    r = await _pay(req, utr=utr)
    assert r.status_code == 400, r.text
    assert (await _sessions(env, req))[0].status == "ACTIVE"


@pytest.mark.asyncio
@pytest.mark.parametrize("proof", [None, "", "data:text/html;base64,PGI+"])
async def test_12_screenshot_is_required_and_validated(env, proof):
    req = await _open(env, await _linked(env))
    r = await _pay(req, proof=proof)
    assert r.status_code in (400, 413, 415, 422), r.text
    assert (await _tx(env, req)).status == TxStatus.ACCOUNT_SUBMITTED


@pytest.mark.asyncio
async def test_12_proof_lands_on_the_session_and_goes_straight_to_admin(env):
    req = await _paid(env)
    tx = await _tx(env, req)
    s = (await _sessions(env, req))[0]
    assert tx.status == TxStatus.SLIP_SUBMITTED and s.status == "PROOF_SUBMITTED"
    assert s.submitted_utr == UTR and json.loads(s.submitted_proofs)
    assert tx.utr is None and tx.merchant_ref is None and tx.admin_utr is None
    assert "payment proof submitted" in await _notes(env, 1)
    again = await _pay(req)
    assert again.status_code == 409
    assert (await req.player.post("/api/secure-payments/details",
                                  json={"token": req.token})).status_code == 409


# ═══ 13 + 14. Admin approval and rejection on the normal screen ══════════════════════════════════
@pytest.mark.asyncio
async def test_13_admin_reviews_and_approves(env):
    req = await _paid(env)
    r = await env.admin.get(f"/api/transactions/{req.txn}/secure-link")
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
    rec = r.json()
    assert rec["canApprove"] and rec["session"]["utr"] == UTR and rec["session"]["proofs"]
    assert rec["session"]["bankDetails"]["accountNumber"] == ACCOUNTS["ACC1"]["account_number"]
    for _ in range(2):                                             # idempotent
        done = await env.admin.post(f"/api/transactions/{req.txn}/done")
        assert done.status_code == 200, done.text
        assert done.json()["status"] == "DEPOSITED" and done.json()["adminRef"] == "ACC1"
    s = (await _sessions(env, req))[0]
    assert s.status == "COMPLETED" and s.verified_by == "Priya Nair"
    assert len(await _events(env, "PROOF_APPROVED")) == 1
    assert (await _merchant_row(env, req))["status"] == "DEPOSITED"


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", [
    pytest.param("unassigned", marks=pytest.mark.skipif(
        not HAS_AUTOMATION,
        reason="failed-delivery (unassigned) path needs automatic allocation (demo-only)")),
    "linked", "opened", "revoked", "expired", "cancelled",
])
async def test_13_nothing_can_be_approved_without_proof(env, stage):
    if stage == "unassigned":
        env.automation["on"] = True
        settings.SECURE_LINK_ENC_KEY = ""                          # delivery fails → secure, no link
        req = await _create(env)
    else:
        req = await _linked(env)
        if stage == "opened":
            await _open(env, req)
        elif stage != "linked":
            await _end(env, req, stage)
    r = await env.admin.post(f"/api/transactions/{req.txn}/done")
    assert r.status_code == 409, r.text
    assert (await _tx(env, req)).status != TxStatus.DEPOSITED


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["reject", "flag-risk"])
async def test_14_admin_rejects_and_the_verdict_is_final(env, route):
    req = await _paid(env)
    r = await env.admin.post(f"/api/transactions/{req.txn}/{route}", json={"reason": REMARK})
    assert r.status_code == 200, r.text
    s = (await _sessions(env, req))[0]
    assert s.status == "REJECTED" and s.verify_remark == REMARK
    assert (await _tx(env, req)).status == TxStatus.REJECTED
    for url in ("done", "reject", "flag-risk"):
        again = await env.admin.post(f"/api/transactions/{req.txn}/{url}", json={"reason": "x"})
        assert again.status_code == 409, f"{url}: {again.text}"
    assert (await _assign(env, req, "ACC2")).status_code == 409
    await _assert_merchant_blind(env, req)


@pytest.mark.asyncio
async def test_14_a_completed_deposit_cannot_be_rejected(env):
    req = await _paid(env)
    assert (await env.admin.post(f"/api/transactions/{req.txn}/done")).status_code == 200
    r = await env.admin.post(f"/api/transactions/{req.txn}/reject", json={"reason": "late"})
    assert r.status_code == 409
    assert (await _tx(env, req)).status == TxStatus.DEPOSITED


# ═══ 15. Supervisor / Manager ════════════════════════════════════════════════════════════════════
@pytest.mark.asyncio
async def test_15_supervisor_and_manager_cannot_reach_proof_or_utr(env):
    req = await _paid(env)
    sid = (await _sessions(env, req))[0].id
    for client in (env.supervisor, env.manager, env.merchant):
        for url in (f"/api/transactions/{req.txn}/secure-link", "/api/admin/secure-payments",
                    f"/api/admin/secure-payments/{sid}",
                    f"/api/admin/secure-payments/{sid}/activity"):
            assert (await client.get(url)).status_code == 403, url
        r = await client.post(f"/api/transactions/{req.txn}/secure-link/revoke", json={})
        assert r.status_code in (403, 409), r.text
    for client, url in ((env.supervisor, "supervisor/approve"), (env.supervisor, "supervisor/reject"),
                        (env.manager, "manager/approve")):
        r = await client.post(f"/api/transactions/{req.txn}/{url}", json={"remark": "ok"})
        assert r.status_code == 409, r.text
    await _assert_merchant_blind(env, req)


# ═══ 16. Cross-merchant ══════════════════════════════════════════════════════════════════════════
@pytest.mark.asyncio
async def test_16_another_merchant_gets_nothing(env):
    req = await _linked(env)
    for url in (f"/api/transactions/{req.txn}/detail", f"/api/transactions/{req.txn}/audit",
                f"/api/transactions/{req.txn}/secure-link"):
        assert (await env.stranger.get(url)).status_code == 403, url
    for url, body in (("slip", {"merchantProof": PNG}), ("cancel", {"reason": "x"}),
                      ("secure-link/revoke", {})):
        r = await env.stranger.post(f"/api/transactions/{req.txn}/{url}", json=body)
        assert r.status_code == 403, f"{url}: {r.status_code} {r.text}"
    assert (await env.stranger.get("/api/transactions/mine")).json() == []
    assert (await _sessions(env, req))[0].status == "ACTIVE"


# ═══ 17. Expiry and opening limit ════════════════════════════════════════════════════════════════
@pytest.mark.asyncio
async def test_17_fifteen_minutes_and_three_openings(env):
    req = await _linked(env)
    s = (await _sessions(env, req))[0]
    assert timedelta(minutes=14, seconds=55) < s.expires_at - s.created_at <= timedelta(minutes=15)
    await _open(env, req)
    for n in (2, 3):
        await _age(env, req, last_access_at=datetime.utcnow() - timedelta(minutes=2))
        r = await req.player.post("/api/secure-payments/activate", json={"token": req.token})
        assert r.status_code == 200 and r.json()["openingNumber"] == n
    await _age(env, req, last_access_at=datetime.utcnow() - timedelta(minutes=2))
    r = await req.player.post("/api/secure-payments/activate", json={"token": req.token})
    assert r.status_code == 429, r.text
    assert (await _sessions(env, req))[0].opening_count == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["validate", "activate", "details"])
async def test_17_expiry_discovered_by_a_request_is_persisted(env, path):
    req = await _open(env, await _linked(env))
    await _age(env, req, expires_at=datetime.utcnow() - timedelta(seconds=1))
    assert (await _merchant_row(env, req))["secureStatus"] == "EXPIRED"     # before any sweep
    await req.player.post(f"/api/secure-payments/{path}", json={"token": req.token})
    assert (await _sessions(env, req))[0].status == "EXPIRED"
    assert len(await _events(env, "LINK_EXPIRED")) == 1
    assert (await _pay(req)).status_code == 409
    # Expiry does not move the deposit: the Admin reissues or rejects it.
    assert (await _tx(env, req)).status == TxStatus.ACCOUNT_SUBMITTED


# ═══ 18 + 21. Device binding, grace, and audited refusals ════════════════════════════════════════
@pytest.mark.asyncio
async def test_18_device_binding_and_refresh_grace(env):
    req = await _open(env, await _linked(env))
    r = await req.player.post("/api/secure-payments/activate", json={"token": req.token})
    assert r.status_code == 200 and r.json()["refreshed"] and r.json()["openingNumber"] == 1
    other = env.client()
    for path in ("activate", "details"):
        r = await other.post(f"/api/secure-payments/{path}", json={"token": req.token})
        assert r.status_code == 403, r.text
        _scan(r.json(), "other device")
    assert (await _sessions(env, req))[0].opening_count == 1


@pytest.mark.asyncio
async def test_21_refused_attempts_are_persisted(env, monkeypatch):
    req = await _open(env, await _linked(env))
    await env.client().post("/api/secure-payments/activate", json={"token": req.token})
    assert len(await _events(env, "UNAUTHORIZED_ACCESS")) == 1
    assert (await _pay(req, csrf="wrong")).status_code == 403
    assert len(await _events(env, "UNAUTHORIZED_ACCESS")) == 2
    await env.client().post("/api/secure-payments/details", json={"token": req.token})
    assert len(await _events(env, "UNAUTHORIZED_ACCESS")) == 3
    await _age(env, req, opening_count=3, last_access_at=datetime.utcnow() - timedelta(minutes=2))
    assert (await req.player.post("/api/secure-payments/activate",
                                  json={"token": req.token})).status_code == 429
    rows = await _events(env, "UNAUTHORIZED_ACCESS")
    assert len(rows) == 4 and not any(r.success for r in rows)
    assert "Suspicious access blocked" in await _notes(env, 1)


# ═══ 19. Revocation and reissue ══════════════════════════════════════════════════════════════════
@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["active", "revoked", "expired"])
async def test_19_reissue_through_the_normal_account_send(env, stage):
    req = await _open(env, await _linked(env))
    if stage != "active":
        await _end(env, req, stage)
    rec = (await env.admin.get(f"/api/transactions/{req.txn}/secure-link")).json()
    assert rec["canReissue"] and rec["canRevoke"] == (stage == "active")
    # Same account when the link is dead; another account while it is still live.
    account = "ACC2" if stage == "active" else "ACC1"
    r = await _assign(env, req, account)
    assert r.status_code == 200, r.text
    new = r.json()["secureLink"]
    assert new and new != req.link
    statuses = [s.status for s in await _sessions(env, req)]
    assert statuses[-1] == "ACTIVE" and statuses.count("ACTIVE") == 1
    assert (await req.player.post("/api/secure-payments/details",
                                  json={"token": req.token})).status_code == 409
    fresh = await _open(env, SimpleNamespace(token=new.split("#", 1)[1]))
    d = (await fresh.player.post("/api/secure-payments/details", json={"token": fresh.token})).json()
    assert d["accountNumber"] == ACCOUNTS[account]["account_number"]


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", [None, "done", "reject"])
async def test_19_no_revoke_or_reissue_once_proof_is_in(env, outcome):
    req = await _paid(env)
    if outcome:
        r = await env.admin.post(f"/api/transactions/{req.txn}/{outcome}", json={"reason": REMARK})
        assert r.status_code == 200, r.text
    before = [(s.id, s.status) for s in await _sessions(env, req)]
    assert (await env.admin.post(f"/api/transactions/{req.txn}/secure-link/revoke",
                                 json={})).status_code == 409
    assert (await _assign(env, req, "ACC2")).status_code == 409
    assert [(s.id, s.status) for s in await _sessions(env, req)] == before


@pytest.mark.asyncio
async def test_19_failed_reissue_leaves_the_current_link_working(env):
    req = await _linked(env)
    async with env.Session() as db:
        (await db.execute(select(AccountMaster).where(
            AccountMaster.reference_number == "ACC2"))).scalar_one().status = "INACTIVE"
        await db.commit()
    assert (await _assign(env, req, "ACC2")).status_code >= 400
    assert [s.status for s in await _sessions(env, req)] == ["ACTIVE"]
    assert (await _tx(env, req)).admin_ref == "ACC1"
    await _open(env, req)


# ═══ 20. No duplicate links ══════════════════════════════════════════════════════════════════════
@pytest.mark.asyncio
async def test_20_database_refuses_a_second_live_link(env):
    req = await _linked(env)
    s = (await _sessions(env, req))[0]
    async with env.Session() as db:
        db.add(SecurePaymentSession(
            transaction_id=s.transaction_id, merchant_id=s.merchant_id, player_reference="x",
            amount=1.0, status="ACTIVE", token_hash="f" * 64))
        with pytest.raises(IntegrityError):
            await db.commit()


@pytest.mark.asyncio
@pytest.mark.skipif(not HAS_AUTOMATION,
                    reason="retry-allocation route belongs to demo-only automatic allocation")
async def test_20_retry_on_a_placed_deposit_creates_nothing(env):
    env.automation["on"] = True
    req = await _create(env)
    r = await env.admin.post(f"/api/transactions/{req.txn}/retry-allocation")
    assert r.status_code == 400, r.text
    assert len(await _sessions(env, req)) == 1


# ═══ 22. Cancellation ════════════════════════════════════════════════════════════════════════════
@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["unassigned", "linked", "opened", "expired"])
async def test_22_cancel_before_proof_kills_the_link(env, stage):
    if stage == "unassigned":
        req = await _create(env)
    else:
        req = await _linked(env)
        if stage == "opened":
            await _open(env, req)
        if stage == "expired":
            await _end(env, req, "expired")
    await _end(env, req, "cancelled")
    assert (await _tx(env, req)).status == TxStatus.CANCELLED
    assert all(s.status in ("REVOKED", "EXPIRED") for s in await _sessions(env, req))
    assert (await _assign(env, req)).status_code >= 400 or stage == "unassigned"
    if stage == "opened":
        assert (await _pay(req)).status_code == 409


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", [None, "done", "reject"])
async def test_22_cancel_after_proof_is_refused(env, outcome):
    req = await _paid(env)
    if outcome:
        await env.admin.post(f"/api/transactions/{req.txn}/{outcome}", json={"reason": REMARK})
    before = (await _tx(env, req)).status
    r = await env.merchant.post(f"/api/transactions/{req.txn}/cancel", json={"reason": "oops"})
    assert r.status_code == 409, r.text
    assert (await _tx(env, req)).status == before


@pytest.mark.asyncio
async def test_22_a_cancelled_unassigned_deposit_gets_no_link(env):
    req = await _create(env)
    await _end(env, req, "cancelled")
    r = await _assign(env, req)
    assert r.status_code == 409, r.text
    assert await _sessions(env, req) == []


# ═══ 23. Automatic allocation that cannot produce a link ═════════════════════════════════════════
@pytest.mark.asyncio
@pytest.mark.skipif(not HAS_AUTOMATION,
                    reason="retry-allocation route belongs to demo-only automatic allocation")
async def test_23_failed_delivery_exposes_nothing_and_can_be_recovered(env, monkeypatch):
    env.automation["on"] = True
    good_key = settings.SECURE_LINK_ENC_KEY
    monkeypatch.setattr(settings, "SECURE_LINK_ENC_KEY", "")
    req = await _create(env)
    assert req.row["status"] == "ACCOUNT_REQUESTED" and req.row["secureStatus"] == "NO_LINK"
    assert req.row["secureDelivery"] is True and req.row["secureLink"] is None
    _scan(req.row, "create response")
    tx = await _tx(env, req)
    assert tx.admin_ref is None and tx.secure_delivery_at is not None
    assert await _sessions(env, req) == []
    assert "SECURE LINK NOT GENERATED" in await _notes(env, 1)
    await _assert_merchant_blind(env, req)

    retry = await env.admin.post(f"/api/transactions/{req.txn}/retry-allocation")
    assert retry.status_code == 409 and "encryption" in retry.json()["detail"], retry.text
    manual = await _assign(env, req)
    assert manual.status_code == 409, manual.text
    assert (await _tx(env, req)).admin_ref is None

    monkeypatch.setattr(settings, "SECURE_LINK_ENC_KEY", good_key)
    retry = await env.admin.post(f"/api/transactions/{req.txn}/retry-allocation")
    assert retry.status_code == 200, retry.text
    assert retry.json()["secureStatus"] == "ACTIVE"
    assert len(await _sessions(env, req)) == 1
    await _assert_merchant_blind(env, req)


# ═══ Bearer token: storage, transport, monitor ═══════════════════════════════════════════════════
@pytest.mark.asyncio
async def test_token_is_sealed_at_rest_and_looked_up_by_hash(env):
    req = await _linked(env)
    s = (await _sessions(env, req))[0]
    assert s.link_token.startswith("enc:v1:") and req.token not in s.link_token
    assert s.token_hash == sl.hash_value(req.token)
    assert sl.decrypt_token(s.link_token) == req.token


@pytest.mark.asyncio
async def test_token_never_travels_in_a_request_url(env):
    req = await _linked(env)
    assert req.link == f"{BASE}/pay#{req.token}"
    for route in main.app.routes:
        if route.path.startswith("/api/secure-payments"):
            assert "{token}" not in route.path
            assert "token" not in [p.name for p in route.dependant.query_params]


@pytest.mark.asyncio
async def test_monitor_is_read_only_and_carries_no_link(env):
    req = await _paid(env)
    rows = (await env.admin.get("/api/admin/secure-payments")).json()
    assert rows[0]["proofSubmitted"] and rows[0]["openingCount"] == 1
    assert "link" not in rows[0] and "utr" not in rows[0] and req.token not in json.dumps(rows)
    sid = rows[0]["id"]
    activity = (await env.root.get(f"/api/admin/secure-payments/{sid}/activity")).json()
    assert {"LINK_GENERATED", "LINK_OPENED", "PROOF_SUBMITTED"} <= {a["eventType"] for a in activity}
    for url in ("select-account", "replace", "revoke", "verify"):
        r = await env.admin.post(f"/api/admin/secure-payments/{sid}/{url}", json={})
        assert r.status_code in (404, 405), url


# ═══════════════════════════════════ LEGACY SECURE_LINK COMPATIBILITY ═══════════════════════════
# The old, unreleased build created rows with deposit_type "SECURE_LINK" and its own creation
# endpoint (since removed). These tests prove that such rows — which may exist on demo — are
# handled safely: approval, rejection, redaction and the Admin UI all work without duplicating
# transactions or leaking details.

async def _legacy_row(env, *, status="ACTIVE", tx_status=TxStatus.ACCOUNT_SUBMITTED,
                      with_proof=False, with_account=True):
    """Insert a legacy SECURE_LINK transaction + session directly in the database (the creation
    endpoint no longer exists). Returns a SimpleNamespace with the ids and optional token."""
    from app.core import secure_links as sl
    async with env.Session() as db:
        tx = Transaction(
            ref="TEMP", type=TxType.DEPOSIT_REQUEST, amount=1000.0,
            status=tx_status, merchant_id=7, merchant_name="BELLAGIO",
            tx_date=date.today(), tx_time="10:00:00",
            deposit_type="SECURE_LINK", member_name="Legacy Player", member_id="legacy1",
            admin_ref="ACC1" if with_account else None,
        )
        db.add(tx)
        await db.flush()
        tx.ref = f"LEG{tx.id:06d}"
        raw_token = sl.new_token()
        session = SecurePaymentSession(
            transaction_id=tx.id, merchant_id=7, player_reference="legacy1",
            amount=1000.0, token_hash=sl.hash_value(raw_token),
            link_token=sl.encrypt_token(raw_token), status=status,
            account_ref="ACC1" if with_account else None,
            account_snapshot=json.dumps(ACCOUNTS["ACC1"]) if with_account else None,
            opening_count=1 if with_proof else 0, max_openings=3,
            expires_at=datetime.utcnow() + timedelta(minutes=15),
        )
        if with_proof:
            session.submitted_utr = UTR
            session.submitted_proofs = json.dumps([PNG])
            session.proof_submitted_at = datetime.utcnow()
            session.device_hash = sl.hash_value("test-device")
            session.csrf_secret = "test-csrf"
        db.add(session)
        await db.commit()
        txn = f"TXN{tx.id:03d}"
    return SimpleNamespace(txn=txn, tx_id=tx.id, ref=tx.ref, token=raw_token, session_id=session.id)


@pytest.mark.asyncio
async def test_legacy_proof_submitted_admin_can_approve(env):
    """The old submit-proof set tx.status to PENDING_APPROVAL. The Admin must still be able to
    Mark Deposited on it through the normal screen."""
    leg = await _legacy_row(env, status="PROOF_SUBMITTED",
                            tx_status=TxStatus.PENDING_APPROVAL, with_proof=True)
    # Admin sees proof and UTR on the secure-link record endpoint.
    rec = (await env.admin.get(f"/api/transactions/{leg.txn}/secure-link")).json()
    assert rec["canApprove"] is True
    assert rec["session"]["utr"] == UTR
    # Mark Deposited succeeds.
    r = await env.admin.post(f"/api/transactions/{leg.txn}/done")
    assert r.status_code == 200, r.text
    result = r.json()
    assert result["status"] == "DEPOSITED"


@pytest.mark.asyncio
async def test_legacy_proof_submitted_admin_can_reject(env):
    """Rejection of a legacy proof-submitted row also works."""
    leg = await _legacy_row(env, status="PROOF_SUBMITTED",
                            tx_status=TxStatus.PENDING_APPROVAL, with_proof=True)
    r = await env.admin.post(f"/api/transactions/{leg.txn}/reject",
                             json={"reason": "legacy row rejected"})
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "REJECTED"


@pytest.mark.asyncio
async def test_legacy_merchant_redaction(env):
    """Merchant APIs must never leak bank details for a legacy SECURE_LINK row."""
    leg = await _legacy_row(env, status="PROOF_SUBMITTED",
                            tx_status=TxStatus.PENDING_APPROVAL, with_proof=True)
    detail = (await env.merchant.get(f"/api/transactions/{leg.txn}/detail")).json()
    dump = json.dumps(detail)
    for secret in SECRETS:
        assert secret not in dump, f"merchant detail leaked: {secret}"


@pytest.mark.asyncio
async def test_legacy_reissue_not_available(env):
    """Legacy active rows must NOT show Reissue, and should show a note explaining why."""
    leg = await _legacy_row(env, status="ACTIVE", tx_status=TxStatus.ACCOUNT_SUBMITTED)
    rec = (await env.admin.get(f"/api/transactions/{leg.txn}/secure-link")).json()
    assert rec["canReissue"] is False
    assert rec["reissueNote"] is not None
    assert "legacy" in rec["reissueNote"].lower()


@pytest.mark.asyncio
async def test_legacy_awaiting_account_reissue_not_available(env):
    """Legacy awaiting-account rows must NOT show Reissue."""
    leg = await _legacy_row(env, status="ACTIVE", tx_status=TxStatus.ACCOUNT_REQUESTED,
                            with_account=False)
    rec = (await env.admin.get(f"/api/transactions/{leg.txn}/secure-link")).json()
    assert rec["canReissue"] is False


@pytest.mark.asyncio
async def test_legacy_revoke_still_works(env):
    """An active legacy link can still be revoked."""
    leg = await _legacy_row(env, status="ACTIVE", tx_status=TxStatus.ACCOUNT_SUBMITTED)
    r = await env.admin.post(f"/api/transactions/{leg.txn}/secure-link/revoke",
                             json={"reason": "clean up"})
    assert r.status_code == 200, r.text


@pytest.mark.asyncio
async def test_legacy_cancel_by_merchant(env):
    """A merchant can cancel a legacy SECURE_LINK row that hasn't been submitted."""
    leg = await _legacy_row(env, status="ACTIVE", tx_status=TxStatus.ACCOUNT_SUBMITTED)
    r = await env.merchant.post(f"/api/transactions/{leg.txn}/cancel",
                                json={"reason": "merchant cancel"})
    assert r.status_code == 200, r.text


@pytest.mark.asyncio
async def test_feature_disabled_legacy_row_can_be_rejected(env, monkeypatch):
    """With the feature flag OFF, a legacy secure deposit can still be rejected."""
    monkeypatch.setattr(settings, "SECURE_LINKS_ENABLED", False)
    leg = await _legacy_row(env, status="PROOF_SUBMITTED",
                            tx_status=TxStatus.PENDING_APPROVAL, with_proof=True)
    r = await env.admin.post(f"/api/transactions/{leg.txn}/reject",
                             json={"reason": "flag off"})
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "REJECTED"


@pytest.mark.asyncio
async def test_feature_disabled_legacy_row_cannot_be_reassigned(env, monkeypatch):
    """With the feature flag OFF, a legacy secure deposit cannot be reassigned."""
    monkeypatch.setattr(settings, "SECURE_LINKS_ENABLED", False)
    leg = await _legacy_row(env, status="EXPIRED", tx_status=TxStatus.ACCOUNT_SUBMITTED)
    r = await env.admin.post(f"/api/transactions/{leg.txn}/account-submit",
                             json={"admin_ref": "ACC2"})
    assert r.status_code in (400, 409), r.text


@pytest.mark.asyncio
async def test_empty_base_url_config_validation():
    """A protected environment with SECURE_LINKS_ENABLED must have a non-empty base URL."""
    from app.core.config import Settings, InsecureConfigurationError, validate_security_config
    with pytest.raises(InsecureConfigurationError, match="SECURE_LINK_BASE_URL"):
        validate_security_config(Settings(
            ENVIRONMENT="production", SECRET_KEY="x" * 48,
            SECURE_LINKS_ENABLED=True,
            SECURE_LINK_ENC_KEY=Fernet.generate_key().decode(),
            SECURE_LINK_BASE_URL="",
        ))


@pytest.mark.asyncio
async def test_https_required_in_production():
    """Production must use HTTPS for the payment link base URL."""
    from app.core.config import Settings, InsecureConfigurationError, validate_security_config
    with pytest.raises(InsecureConfigurationError, match="HTTPS"):
        validate_security_config(Settings(
            ENVIRONMENT="production", SECRET_KEY="x" * 48,
            SECURE_LINKS_ENABLED=True,
            SECURE_LINK_ENC_KEY=Fernet.generate_key().decode(),
            SECURE_LINK_BASE_URL="http://pay.example.com",
        ))
    # Demo allows HTTP for local dev.
    validate_security_config(Settings(
        ENVIRONMENT="demo", SECRET_KEY="x" * 48,
        SECURE_LINKS_ENABLED=True,
        SECURE_LINK_ENC_KEY=Fernet.generate_key().decode(),
        SECURE_LINK_BASE_URL="http://localhost:3000",
    ))


@pytest.mark.asyncio
async def test_deposit_then_immediate_account_submit(env):
    """Create a deposit via one HTTP request (its own db session), then immediately assign an
    account via a second HTTP request (a completely separate db session). This exercises the real
    commit-timing path: the first request's ``get_db`` must have committed before the second
    request reads the row. We verify via a third independent read."""
    # Request 1: merchant creates deposit (own db session, committed on response).
    req = await _create(env, "IMPS")
    # Verify the row was committed by reading it in a fresh db session.
    async with env.Session() as db:
        tx = (await db.execute(
            select(Transaction).where(Transaction.id == req.tx_id))).scalar_one_or_none()
        assert tx is not None, "Transaction not committed after create response"
        assert tx.status == TxStatus.ACCOUNT_REQUESTED
    # Request 2: admin assigns account (own db session, completely separate).
    r = await _assign(env, req, "ACC1")
    assert r.status_code == 200, r.text
    row = r.json()
    assert row["status"] == "ACCOUNT_SUBMITTED"
    # Verify via a third independent session that the secure session was also committed.
    async with env.Session() as db:
        s = (await db.execute(
            select(SecurePaymentSession).where(
                SecurePaymentSession.transaction_id == req.tx_id,
                SecurePaymentSession.status == "ACTIVE",
            ))).scalar_one_or_none()
        assert s is not None, "SecurePaymentSession not committed after account-submit"
        assert s.account_ref == "ACC1"


# ═══════════════════════════════════ OLD /pay/<token> TOKEN STATES ═══════════════════════════
# The backend receives only the raw token string (never the URL path), so "old URL handling" at
# the backend level means: the same token that the old code generated can still be validated,
# activated, etc. The frontend path-to-fragment rewrite is verified visually in the browser.

@pytest.mark.asyncio
async def test_old_token_valid_active_link(env):
    """A token from a legacy ACTIVE session can be validated via the public API."""
    leg = await _legacy_row(env, status="ACTIVE", tx_status=TxStatus.ACCOUNT_SUBMITTED)
    r = await env.client().post("/api/secure-payments/validate", json={"token": leg.token})
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["status"] == "ACTIVE"
    assert "accountNumber" not in data  # validate never leaks bank details


@pytest.mark.asyncio
async def test_old_token_expired_link(env):
    """A token from an EXPIRED session returns the right status and no bank details."""
    leg = await _legacy_row(env, status="EXPIRED", tx_status=TxStatus.ACCOUNT_SUBMITTED)
    r = await env.client().post("/api/secure-payments/validate", json={"token": leg.token})
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["status"] == "EXPIRED"


@pytest.mark.asyncio
async def test_old_token_revoked_link(env):
    """A token from a REVOKED session returns the right status."""
    leg = await _legacy_row(env, status="REVOKED", tx_status=TxStatus.ACCOUNT_SUBMITTED)
    r = await env.client().post("/api/secure-payments/validate", json={"token": leg.token})
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "REVOKED"


@pytest.mark.asyncio
async def test_old_token_invalid_returns_404(env):
    """A completely invalid token is rejected with 404."""
    r = await env.client().post("/api/secure-payments/validate",
                                json={"token": "this-is-not-a-real-token"})
    assert r.status_code == 404, r.text


@pytest.mark.asyncio
async def test_old_token_activate_no_bank_details_before_binding(env):
    """Before the device binding (activation), no bank details are exposed — not even through
    the validate endpoint."""
    leg = await _legacy_row(env, status="ACTIVE", tx_status=TxStatus.ACCOUNT_SUBMITTED)
    # Validate (pre-activation): must not contain bank details.
    r = await env.client().post("/api/secure-payments/validate", json={"token": leg.token})
    assert r.status_code == 200
    data = r.json()
    for secret in SECRETS:
        assert secret not in json.dumps(data), f"validate leaked: {secret}"
    # Activate: returns session info but bank details come only from /details.
    player = env.client()
    act = await player.post("/api/secure-payments/activate", json={"token": leg.token})
    assert act.status_code == 200
    act_data = act.json()
    for secret in SECRETS:
        assert secret not in json.dumps(act_data), f"activate leaked: {secret}"


# ── Hardening regressions (H1, H2, H3, H4) ─────────────────────────────────────────────────────
@pytest.mark.asyncio
async def test_H1_merchant_reports_hide_admin_approver_on_secure_rows(env):
    """H1: merchant Reports/exports must not name the Admin approver on a secure deposit.

    Covers approverUsername / approverFullName / approverRole as well as approvedBy / processedBy.
    An UNCHANGED ordinary deposit in the same window keeps those fields, so the redaction is
    scoped and not a full column drop."""
    # Secure deposit: created, assigned by Admin, player pays and Admin approves.
    sec = await _open(env, await _linked(env))
    r = await _pay(sec); assert r.status_code == 200, r.text
    r = await env.admin.post(f"/api/transactions/{sec.txn}/done"); assert r.status_code == 200, r.text
    # Ordinary deposit: untouched flow — merchant uploads a slip and Admin approves.
    plain = await _create(env, method="UPI")
    # Give it an account the ordinary way, then upload a slip, then approve.
    monkey_account = None
    # Turn SECURE_LINKS off for this one so the Admin's account-submit produces a normal account
    # send (no secure link). The feature's secure-marker is permanent only on rows whose
    # secure_delivery_at is already set, so plain stays plain.
    import pytest as _pytest  # avoid circular typing
    with _pytest.MonkeyPatch.context() as mp:
        mp.setattr(settings, "SECURE_LINKS_ENABLED", False)
        r = await env.admin.post(f"/api/transactions/{plain.txn}/account-submit",
                                 json={"adminRef": "ACC2"})
        assert r.status_code == 200, r.text
        r = await env.merchant.post(f"/api/transactions/{plain.txn}/slip",
                                    json={"merchantProof": PNG, "merchantRef": "PLAIN123456"})
        assert r.status_code == 200, r.text
        r = await env.admin.post(f"/api/transactions/{plain.txn}/done"); assert r.status_code == 200, r.text
    # Fetch the merchant Reports payload — both rows are in the merchant's window.
    r = await env.merchant.get("/api/transactions/reports")
    assert r.status_code == 200, r.text
    rows = {t["ref"]: t for t in r.json().get("transactions", [])}
    assert sec.ref in rows and plain.ref in rows, rows.keys()
    s, p = rows[sec.ref], rows[plain.ref]
    # Secure row: every admin-identity field is null.
    for k in ("approvedBy", "processedBy", "approverRole", "approverUsername", "approverFullName"):
        assert s.get(k) in (None, "", []), f"secure row leaked {k}={s.get(k)!r}"
    # Nothing from SECRETS reaches the merchant Reports row either.
    s_json = json.dumps(s)
    for secret in SECRETS:
        assert secret not in s_json, f"reports leaked secret on secure row: {secret}"
    # Ordinary row (control): at least one approver field is populated — the redaction is
    # strictly scoped to secure deposits.
    assert any(p.get(k) for k in ("approvedBy", "processedBy", "approverUsername")), p


@pytest.mark.asyncio
async def test_H1_transactions_endpoints_hide_approver_identity_on_secure_rows(env):
    """H1 (defense in depth): the per-tx serializer also strips approverRole/Username/FullName so
    nothing reaches the merchant through /mine, /mine/paged or the detail endpoint."""
    req = await _open(env, await _linked(env))
    await _pay(req)
    r = await env.admin.post(f"/api/transactions/{req.txn}/done")
    assert r.status_code == 200, r.text
    # /mine list
    r = await env.merchant.get("/api/transactions/mine")
    assert r.status_code == 200, r.text
    row = next(t for t in r.json() if t["ref"] == req.ref)
    for k in ("approverRole", "approverUsername", "approverFullName",
              "approvedBy", "processedBy", "adminUsername"):
        assert row.get(k) in (None, "", []), f"/mine leaked {k}={row.get(k)!r}"
    # Detail endpoint
    r = await env.merchant.get(f"/api/transactions/{req.txn}/detail")
    assert r.status_code == 200, r.text
    detail = r.json()
    for k in ("approverRole", "approverUsername", "approverFullName",
              "approvedBy", "processedBy", "adminUsername"):
        assert detail.get(k) in (None, "", []), f"/detail leaked {k}={detail.get(k)!r}"


@pytest.mark.asyncio
async def test_H2_telegram_account_submitted_body_contains_no_bank_details(env):
    """H2: the real _build() template renders only reference, member-id/name and timestamp — no
    receiving-account text, IFSC, UPI, UTR or proof. This locks that contract so a future
    template change cannot silently leak."""
    from app.services import tg_notify
    from app.models.models import Transaction as _Tx
    # Build a secure tx row representative of what _account_submit would hand to tg_notify.
    tx = _Tx(
        id=424242, ref="DEP000042", type=TxType.DEPOSIT_REQUEST, amount=5000.0,
        status=TxStatus.ACCOUNT_SUBMITTED, merchant_id=7, merchant_name="BELLAGIO",
        member_id="player123", member_name="Ravi Kumar",
        tx_date=date.today(), tx_time="10:00:00",
        deposit_type="UPI",
        admin_bank_details="HDFC Bank\nA/C 990011223344556\nIFSC HDFC0001234",
        admin_upi_id="northwind.recv@hdfcbank",
        admin_ref="ACC1",
        secure_delivery_at=datetime.utcnow(),
        creator_username="u7",
    )
    body = tg_notify._build(tx, "account_submitted", requested_by="Ravi Kumar")
    # Every receiving-account / proof / UTR-adjacent string is absent.
    for secret in [
        "990011223344556", "HDFC0001234", "HDFC Bank", "northwind.recv@hdfcbank",
        "ACC1", UTR, "admin_bank_details", "admin_upi_id", "admin_ref", "adminBankDetails",
        "adminUpiId", "accountNumber", "ifsc", "proof", "utr",
    ]:
        assert secret.lower() not in body.lower(), f"TG account_submitted leaked: {secret}\nBODY:\n{body}"
    # Positive: the body still carries the four core lines so the merchant knows what to log in for.
    assert "DEP000042" in body and "player123" in body and "Ravi Kumar" in body


@pytest.mark.asyncio
async def test_H3_player_endpoints_refuse_tokens_in_url_path_or_query(env):
    """H3: the backend accepts the bearer token only in the request body. The legacy GET
    /validate/{token}, GET /details?token=, and POST /submit-proof?token= surfaces are gone."""
    req = await _linked(env)
    # Legacy GET /validate/{token}: no such route.
    r = await env.client().get(f"/api/secure-payments/validate/{req.token}")
    assert r.status_code in (404, 405), r.status_code
    # Legacy GET /details?token=: no such route.
    r = await env.client().get(f"/api/secure-payments/details?token={req.token}")
    assert r.status_code in (404, 405), r.status_code
    # Legacy POST /submit-proof?token= (token in query string): without a device cookie this must
    # not succeed. The POST route exists but the token must be read from the body only; the current
    # route does exactly that, so a body-less call fails with 422/400/403, never 200.
    r = await env.client().post(
        f"/api/secure-payments/submit-proof?token={req.token}",
        json={"utr": UTR, "proof": PNG})
    assert r.status_code != 200, r.text


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_id", ["abc", "DEP000001", "TXNxyz", "..", "9999999"])
async def test_H4_guard_and_get_tx_return_404_on_unresolvable_ids(env, bad_id):
    """H4: a ref-style or garbage tx_id resolves to 404 at both _get_tx and _guard_secure_rows,
    never 500. The last id ("9999999") is numeric but names no row — same 404."""
    # Mutating route on a non-existent / unresolvable id (merchant-auth).
    r = await env.merchant.post(f"/api/transactions/{bad_id}/slip",
                                json={"utr": "X", "proof": PNG})
    assert r.status_code in (404, 403), r.status_code      # 403 if guard refuses before resolve
    # GET detail path (unauthenticated-side also 401/404): Admin here to isolate the parser.
    r = await env.admin.get(f"/api/transactions/{bad_id}/detail")
    assert r.status_code == 404, r.status_code


@pytest.mark.asyncio
async def test_H4_secure_guard_cannot_be_bypassed_with_alternate_id_format(env):
    """H4: a secure deposit refuses mutating requests even when the caller uses the TXN prefix,
    leading zeros, or any other equivalent spelling of the id."""
    req = await _open(env, await _linked(env))
    await _pay(req)
    for spelling in (str(req.tx_id), f"TXN{req.tx_id:03d}", f"TXN{req.tx_id:06d}",
                     f"{req.tx_id:04d}"):
        r = await env.merchant.post(f"/api/transactions/{spelling}/slip",
                                    json={"utr": "X", "proof": PNG})
        assert r.status_code == 409, f"{spelling}: {r.status_code} {r.text}"


@pytest.mark.asyncio
async def test_admin_monitor_pagination_is_bounded(env):
    """Secondary: the admin monitor accepts limit/offset and clamps to a safe window."""
    # Build 3 secure sessions.
    for _ in range(3):
        await _linked(env)
    r = await env.admin.get("/api/admin/secure-payments?limit=2")
    assert r.status_code == 200, r.text
    assert len(r.json()) == 2
    # Clamp: limit far above 500 is capped (no 500-error path).
    r = await env.admin.get("/api/admin/secure-payments?limit=99999")
    assert r.status_code == 200
    # Clamp: negative offset becomes 0.
    r = await env.admin.get("/api/admin/secure-payments?offset=-5")
    assert r.status_code == 200
    # Clamp: non-numeric offset is a 422 from FastAPI's type coercion.
    r = await env.admin.get("/api/admin/secure-payments?offset=abc")
    assert r.status_code == 422
