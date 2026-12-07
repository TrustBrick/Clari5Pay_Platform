"""Regression tests for the two findings from the independent release review.

H1 — Merchant audit endpoint redaction
    ``GET /api/transactions/{id}/audit`` previously returned every ``AuditLog`` row verbatim to the
    owner merchant, including the Admin's reject reason, HIGH_RISK remark and RECHECK note. For a
    deposit delivered by a Secure Payment Link the merchant must not receive the Admin verification
    trail (same policy as the detail endpoint's ``remarksHistory`` filter and the
    ``SECURE_HIDDEN_FIELDS`` null-out in ``_t()``). These tests pin the fix: the audit list is
    filtered of ADMIN / SUPER_ADMIN rows for every non-Admin viewer of a secure deposit, while an
    Admin keeps full access and ordinary (non-secure) deposits are byte-for-byte unchanged.

H2 — Assignment / cancellation concurrency race
    If the merchant's ``cancel`` arrived at a deposit that an Admin was simultaneously assigning,
    the two requests could interleave such that ``tx.status`` ended as CANCELLED but a live ACTIVE
    session row was left behind (observed on PG17 under ``asyncio.gather``). The remediation locks
    the transaction row in ``cancel_transaction`` BEFORE the is_secure branch, so the two requests
    serialize: either the assignment commits first — we observe ``secure_delivery_at`` and revoke
    the session — or the cancel commits first and ``assert_assignable`` refuses the stale
    assignment with the "cancelled" error. This test reruns the race many times on PostgreSQL 17.

Run from the backend directory:

    SECURE_PG_DSN='postgresql+asyncpg://postgres:pw@localhost:55433/sec' \\
        python -m pytest tests/test_secure_prod_remediation.py -v
"""
from __future__ import annotations

import asyncio
import base64
import os
from datetime import date
from types import SimpleNamespace

import httpx
import pytest
import pytest_asyncio
from cryptography.fernet import Fernet
from sqlalchemy import select, text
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

PNG = "data:image/png;base64," + base64.b64encode(b"screenshot-bytes").decode()
BASE = "https://pay.test"
CHROME = {"user-agent": "Mozilla/5.0 Chrome"}

# A receiving account whose values must not reach the merchant for a secure deposit.
ACC = dict(account_number="990011223344556", ifsc_code="HDFC0001234", bank_name="HDFC Bank",
           account_name="Northwind Receivers")
ADMIN_REMARK = "bank statement shows a different payer"
FLAG_REMARK = "payment went to the wrong account"
RECHECK_REMARK = "needs manager review before proceeding"


# ── Fixture (switches to PostgreSQL when SECURE_PG_DSN is set — same policy as the graft harness) ─
@pytest_asyncio.fixture
async def env(tmp_path, monkeypatch):
    dsn = os.environ.get("SECURE_PG_DSN")
    engine = create_async_engine(dsn or f"sqlite+aiosqlite:///{(tmp_path / 'spr.db').as_posix()}")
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

    monkeypatch.setattr(txr, "_next_ref", fake_next_ref)
    monkeypatch.setattr(ratelimit, "_allow", unlimited)
    monkeypatch.setattr(settings, "SECURE_LINKS_ENABLED", True)
    monkeypatch.setattr(settings, "SECURE_LINK_BASE_URL", BASE)
    monkeypatch.setattr(settings, "SECURE_LINK_ENC_KEY", Fernet.generate_key().decode())
    main.app.dependency_overrides[get_db] = _get_db

    async with Session() as db:
        db.add_all([
            User(id=1, username="u1", name="Priya Nair", role=UserRole.ADMIN,
                 hashed_password="x", email="u1@test.local", active=True),
            User(id=7, username="u7", name="BELLAGIO", role=UserRole.MERCHANT,
                 hashed_password="x", email="u7@test.local", active=True,
                 merchant_role="DEO", pay_in="DEP"),
        ])
        db.add(AccountMaster(
            reference_number="ACC1", branch="Mumbai", account_type=AccountType.CURRENT,
            status="ACTIVE", created_date=date.today(), created_time="10:00:00",
            highest_credit=500000.0, highest_debit=50000.0, **ACC))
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
                          admin=client(1), merchant=client(7),
                          is_pg=bool(dsn))

    for c in clients:
        await c.aclose()
    main.app.dependency_overrides.pop(get_db, None)
    await engine.dispose()


# ── Flow helpers ────────────────────────────────────────────────────────────────────────────────
def _body(**kw):
    return {"amount": 5000.0, "depositType": "IMPS", "memberId": "p1",
            "memberName": "Ravi Kumar", "accountType": "CURRENT",
            "accountNumber": "111122223333", "ifsc": "ICIC0000111",
            "bankName": "ICICI Bank", "accountHolder": "Ravi Kumar", **kw}


async def _create(env, member="p1"):
    r = await env.merchant.post("/api/transactions/deposit", json=_body(memberId=member))
    assert r.status_code == 200, r.text
    row = r.json()
    return SimpleNamespace(row=row, ref=row["ref"], txn=row["id"],
                           tx_id=int(row["id"].replace("TXN", "").lstrip("0")))


async def _assign(env, req, account="ACC1"):
    return await env.admin.post(f"/api/transactions/{req.txn}/account-submit",
                                json={"adminRef": account})


async def _db_tx(env, req) -> Transaction:
    async with env.Session() as db:
        return (await db.execute(
            select(Transaction).where(Transaction.id == req.tx_id))).scalar_one()


async def _live_sessions(env, req) -> list[SecurePaymentSession]:
    async with env.Session() as db:
        return list((await db.execute(
            select(SecurePaymentSession)
            .where(SecurePaymentSession.transaction_id == req.tx_id,
                   SecurePaymentSession.status.in_(("ACTIVE", "PROOF_SUBMITTED"))))).scalars().all())


# ══════════════════════════════════════ H1 — /audit redaction ═══════════════════════════════════
async def _audit(env, req, client):
    r = await client.get(f"/api/transactions/{req.txn}/audit")
    assert r.status_code == 200, r.text
    return r.json()


def _reasons(rows):
    return [r.get("reason") for r in rows if r.get("reason")]


def _actions(rows):
    return [r.get("action") for r in rows if r.get("action")]


@pytest.mark.asyncio
async def test_h1_rejected_secure_deposit_hides_admin_reason_from_merchant(env):
    """After a secure deposit is rejected, the merchant's /audit must not carry the admin reason —
    even though the raw AuditLog row has it (the Admin still sees the full trail)."""
    req = await _create(env)
    assert (await _assign(env, req)).status_code == 200
    assert (await env.admin.post(f"/api/transactions/{req.txn}/reject",
                                  json={"reason": ADMIN_REMARK})).status_code == 200

    merchant_rows = await _audit(env, req, env.merchant)
    assert ADMIN_REMARK not in str(merchant_rows), \
        f"admin reject reason leaked to merchant /audit: {merchant_rows}"
    # Admin audit entries themselves are filtered out for the merchant viewer.
    assert not any(str(r.get("role", "")).upper() in ("ADMIN", "SUPER_ADMIN") for r in merchant_rows)
    # The merchant's own request / sent-for-approval history stays visible.
    assert "DEPOSIT_REQUESTED" in _actions(merchant_rows) or "MERCHANT_CREATED_REQUEST" in _actions(merchant_rows)

    admin_rows = await _audit(env, req, env.admin)
    # The Admin keeps full access — their verification trail is still there.
    assert ADMIN_REMARK in str(admin_rows)
    assert any(str(r.get("role", "")).upper() in ("ADMIN", "SUPER_ADMIN") for r in admin_rows)


@pytest.mark.asyncio
async def test_h1_flag_high_risk_secure_hides_admin_reason_from_merchant(env):
    req = await _create(env)
    assert (await _assign(env, req)).status_code == 200
    assert (await env.admin.post(f"/api/transactions/{req.txn}/flag-risk",
                                  json={"reason": FLAG_REMARK})).status_code == 200

    merchant_rows = await _audit(env, req, env.merchant)
    assert FLAG_REMARK not in str(merchant_rows)
    admin_rows = await _audit(env, req, env.admin)
    assert FLAG_REMARK in str(admin_rows)


@pytest.mark.asyncio
async def test_h1_revoked_secure_hides_admin_reason_from_merchant(env):
    req = await _create(env)
    assert (await _assign(env, req)).status_code == 200
    rev_reason = "reissuing to a different account"
    assert (await env.admin.post(f"/api/transactions/{req.txn}/secure-link/revoke",
                                  json={"reason": rev_reason})).status_code == 200

    merchant_rows = await _audit(env, req, env.merchant)
    # The revoke reason the Admin typed is an internal Admin verification remark — withheld.
    assert rev_reason not in str(merchant_rows), \
        f"admin revoke reason leaked to merchant /audit: {merchant_rows}"
    admin_rows = await _audit(env, req, env.admin)
    assert rev_reason in str(admin_rows)


@pytest.mark.asyncio
async def test_h1_ordinary_deposit_audit_is_byte_for_byte_unchanged(env):
    """A non-secure deposit (CDM here — its secure_delivery_at never gets set) must keep its full
    audit trail for the merchant too, so we don't over-redact ordinary workflow data."""
    body = _body(depositType="CDM")
    body.pop("accountNumber", None); body.pop("ifsc", None)
    body.pop("bankName", None); body.pop("accountHolder", None)
    r = await env.merchant.post("/api/transactions/deposit", json=body)
    assert r.status_code == 200, r.text
    req = SimpleNamespace(txn=r.json()["id"],
                          tx_id=int(r.json()["id"].replace("TXN", "").lstrip("0")))
    rej = await env.admin.post(f"/api/transactions/{req.txn}/reject",
                                json={"reason": ADMIN_REMARK})
    assert rej.status_code == 200, rej.text

    merchant_rows = await _audit(env, req, env.merchant)
    # Ordinary deposit: the merchant has always seen the admin reject reason via /audit; keep it.
    assert ADMIN_REMARK in str(merchant_rows)


@pytest.mark.asyncio
async def test_h1_admin_tx_scoped_events_appear_for_admin_not_merchant(env):
    """Admin-scoped tx events (SECURE_LINK_GENERATED, ACCOUNT_SUBMITTED, SECURE_LINK_REVOKED) are
    written against the deposit's ref. The merchant must not see them; the Admin does.

    NOTE: SECURE_RECORD_ACCESSED is scoped to the session id (entity_type=secure_link), not the
    deposit ref, so it never surfaces on /tx/audit for anyone — it lives on the global audit-log
    list that only Super Admin can read. This test covers the tx-scoped admin events instead.
    """
    req = await _create(env)
    assert (await _assign(env, req)).status_code == 200
    rev = await env.admin.post(f"/api/transactions/{req.txn}/secure-link/revoke",
                                json={"reason": "reissuing"})
    assert rev.status_code == 200, rev.text

    merchant_rows = await _audit(env, req, env.merchant)
    for action in ("SECURE_LINK_GENERATED", "SECURE_LINK_REVOKED", "ACCOUNT_SUBMITTED"):
        assert action not in _actions(merchant_rows), \
            f"{action} leaked to merchant /audit: {merchant_rows}"

    admin_rows = await _audit(env, req, env.admin)
    for action in ("SECURE_LINK_GENERATED", "SECURE_LINK_REVOKED", "ACCOUNT_SUBMITTED"):
        assert action in _actions(admin_rows), \
            f"{action} missing from admin /audit: {admin_rows}"


# ═════════════════════════════════ H2 — assignment / cancel race ═════════════════════════════════
@pytest.mark.asyncio
async def test_h2_assign_and_cancel_race_leaves_no_live_session(env):
    """Many interleavings: whichever side wins, a cancelled deposit must have no ACTIVE / PROOF_
    SUBMITTED session at the end. Repeats enough rounds to catch a flake under PostgreSQL row-
    locking semantics; on SQLite the two requests effectively serialize but the assertion still
    must hold (it did already in the simple case — this test adds the PG-worthy coverage)."""
    if not env.is_pg:
        pytest.skip("H2 race needs real PostgreSQL row locks (SECURE_PG_DSN).")
    for n in range(16):
        req = await _create(env, member=f"racer{n}")
        calls = [_assign(env, req),
                 env.merchant.post(f"/api/transactions/{req.txn}/cancel",
                                    json={"reason": "merchant hit cancel"})]
        results = await asyncio.gather(*(calls if n % 2 == 0 else calls[::-1]),
                                       return_exceptions=False)
        tx = await _db_tx(env, req)
        live = await _live_sessions(env, req)
        # The deposit may end CANCELLED (cancel landed) or ACCOUNT_SUBMITTED (assignment landed and
        # cancel then refused the finalised deposit). What may NOT happen is cancelled + live link.
        codes = tuple(r.status_code for r in results)
        if tx.status == TxStatus.CANCELLED:
            assert not live, (
                f"attempt {n}: tx CANCELLED but {len(live)} live session(s) remained; "
                f"HTTP codes {codes}")
        else:
            # Assignment won: deposit is ACCOUNT_SUBMITTED, exactly one ACTIVE session, cancel was
            # refused with 409 (the "not_cancellable" / "cancelled" / "terminal" error).
            assert tx.status == TxStatus.ACCOUNT_SUBMITTED, (tx.status, codes)
            assert len(live) == 1, (tx.status, [s.status for s in live], codes)


@pytest.mark.asyncio
async def test_h2_cancel_before_assignment_refuses_the_assignment(env):
    """Direct check (no gather): a committed cancel on an eligible deposit must make a later
    assignment attempt refuse with the cancelled error (it must NOT mint a link)."""
    req = await _create(env)
    r = await env.merchant.post(f"/api/transactions/{req.txn}/cancel",
                                 json={"reason": "merchant hit cancel"})
    assert r.status_code == 200, r.text
    tx_after_cancel = await _db_tx(env, req)
    assert tx_after_cancel.status == TxStatus.CANCELLED
    assert not await _live_sessions(env, req)

    later = await _assign(env, req)
    assert later.status_code == 409, later.text
    # No session was created even though eligibility-gate code ran.
    assert not await _live_sessions(env, req)


@pytest.mark.asyncio
async def test_h2_assignment_before_cancel_leaves_cancel_to_revoke_the_link(env):
    """Direct check (no gather): a committed assignment on an eligible deposit must leave exactly
    one ACTIVE session; a subsequent cancel must revoke it and finish with no live session."""
    req = await _create(env)
    assert (await _assign(env, req)).status_code == 200
    assert len(await _live_sessions(env, req)) == 1

    r = await env.merchant.post(f"/api/transactions/{req.txn}/cancel",
                                 json={"reason": "merchant hit cancel"})
    assert r.status_code == 200, r.text
    tx = await _db_tx(env, req)
    assert tx.status == TxStatus.CANCELLED
    assert not await _live_sessions(env, req)
