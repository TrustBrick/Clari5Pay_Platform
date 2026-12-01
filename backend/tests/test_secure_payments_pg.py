"""PostgreSQL concurrency tests for Secure Payment Link account assignment.

These exercise the REAL row-locking (`SELECT ... FOR UPDATE`) that SQLite cannot, so they run only
when a PostgreSQL DSN is provided via the SECURE_PG_DSN env var — otherwise they skip. Set it to a
throwaway database, e.g.:

    docker run -d --name sp-pg-test -e POSTGRES_PASSWORD=pw -e POSTGRES_DB=sptest -p 55987:5432 postgres:18-alpine
    SECURE_PG_DSN=postgresql+asyncpg://postgres:pw@localhost:55987/sptest \
        python -m pytest tests/test_secure_payments_pg.py -v

They prove two properties under genuine concurrency:
  1. Two Admins selecting the SAME account for DIFFERENT requests cannot exceed the account's daily
     credit — exactly one succeeds, the other is refused with `account_capacity`.
  2. Two Admins selecting an account for the SAME request cannot both succeed — exactly one wins,
     the other is refused with `already_selected`.
"""
from __future__ import annotations

import asyncio
import os
from datetime import date

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.api.routes import transactions as txr
from app.db.session import Base
from app.models.models import (
    AccountMaster, AccountType, SecurePaymentSession, Transaction, User, UserRole,
)
from app.services import secure_payments as svc

DSN = os.environ.get("SECURE_PG_DSN")
pytestmark = pytest.mark.skipif(not DSN, reason="SECURE_PG_DSN not set (PostgreSQL required)")


@pytest.fixture(autouse=True)
def safe_refs(monkeypatch):
    counter = {"n": 0}

    async def fake_next_ref(db, kind, code=None):
        counter["n"] += 1
        return f"DEP{counter['n']:06d}"

    monkeypatch.setattr(txr, "_next_ref", fake_next_ref)


@pytest_asyncio.fixture
async def engine():
    eng = create_async_engine(DSN, pool_size=5, max_overflow=5)
    # Fresh schema each run so tests are independent.
    async with eng.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
        await conn.run_sync(Base.metadata.create_all)
    yield eng
    await eng.dispose()


async def _seed(Session, *, account_credit, n_requests):
    """Create an admin, a merchant, one account and `n_requests` PENDING_ACCOUNT sessions."""
    async with Session() as db:
        admin = User(username="admin1", name="Priya", role=UserRole.ADMIN, hashed_password="x",
                     email="a@t.local", active=True)
        merchant = User(username="op", name="BELLAGIO", role=UserRole.MERCHANT, hashed_password="x",
                        email="m@t.local", merchant_role="DEO", pay_in="DEP", active=True)
        db.add_all([admin, merchant]); await db.flush()
        db.add(AccountMaster(reference_number="ACC1", account_name="Recv", account_number="AC0001",
                             ifsc_code="HDFC0001234", bank_name="HDFC Bank", branch="Mumbai",
                             account_type=AccountType.CURRENT, status="ACTIVE", created_date=date.today(),
                             created_time="10:00:00", highest_credit=account_credit, highest_debit=0.0))
        sids = []
        for i in range(n_requests):
            res = await svc.create_session(db, merchant=merchant, player_reference=f"P{i}",
                                           amount=5000.0, max_openings=3)
            sids.append(res.session.id)
        await db.commit()
        return admin.id, sids


@pytest.mark.asyncio
async def test_concurrent_selection_cannot_exceed_capacity(engine):
    """Capacity for ONE 5000 deposit; two Admins select the same account for two requests at once."""
    Session = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    admin_id, sids = await _seed(Session, account_credit=6000.0, n_requests=2)

    async def worker(session_id):
        async with Session() as db:
            admin = (await db.execute(select(User).where(User.id == admin_id))).scalar_one()
            s = (await db.execute(select(SecurePaymentSession)
                 .where(SecurePaymentSession.id == session_id).with_for_update())).scalar_one()
            try:
                await svc.select_account(db, s, account_ref="ACC1", admin=admin, ttl_minutes=15)
                await db.commit()
                return "ok"
            except svc.SecureLinkError as e:
                await db.rollback()
                return e.code

    results = await asyncio.gather(worker(sids[0]), worker(sids[1]))
    assert results.count("ok") == 1, results
    assert results.count("account_capacity") == 1, results
    # Exactly one session became ACTIVE; the account's daily credit (6000) was not exceeded.
    async with Session() as db:
        active = (await db.execute(select(SecurePaymentSession)
                  .where(SecurePaymentSession.status == svc.ACTIVE))).scalars().all()
        assert len(active) == 1


@pytest.mark.asyncio
async def test_concurrent_selection_same_request_one_winner(engine):
    """Two Admins select an account for the SAME request simultaneously — one wins, one rejected."""
    Session = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    admin_id, sids = await _seed(Session, account_credit=500000.0, n_requests=1)
    sid = sids[0]

    async def worker():
        async with Session() as db:
            admin = (await db.execute(select(User).where(User.id == admin_id))).scalar_one()
            s = (await db.execute(select(SecurePaymentSession)
                 .where(SecurePaymentSession.id == sid).with_for_update())).scalar_one()
            try:
                await svc.select_account(db, s, account_ref="ACC1", admin=admin, ttl_minutes=15)
                await db.commit()
                return "ok"
            except svc.SecureLinkError as e:
                await db.rollback()
                return e.code

    results = await asyncio.gather(worker(), worker())
    assert results.count("ok") == 1, results
    assert results.count("already_selected") == 1, results
    async with Session() as db:
        txs = (await db.execute(select(Transaction))).scalars().all()
        assert len(txs) == 1  # no duplicate deposit
