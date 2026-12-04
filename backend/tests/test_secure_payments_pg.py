"""PostgreSQL tests for Secure Payment Links: the real row locks and constraints SQLite cannot show.

They run only when a PostgreSQL DSN is provided in SECURE_PG_DSN — otherwise they skip. Point it at
a THROWAWAY database: every test drops and recreates its tables.

    docker run -d --name sp-pg-test -e POSTGRES_PASSWORD=pw -e POSTGRES_DB=sptest -p 55987:5432 postgres:18-alpine
    SECURE_PG_DSN=postgresql+asyncpg://postgres:pw@localhost:55987/sptest \
        python -m pytest tests/test_secure_payments_pg.py tests/test_secure_payments.py -v

(With SECURE_PG_DSN set, the whole HTTP suite in test_secure_payments.py runs on PostgreSQL too.)
Each concurrent request below is its own HTTP request, database session and connection.
"""
from __future__ import annotations

import asyncio
import os
from datetime import datetime, timedelta

import pytest
from sqlalchemy import select, text

from app.models.models import AccountMaster, SecurePaymentSession, Transaction, TxStatus
from test_secure_payments import (  # noqa: F401 — `env` is a fixture
    PNG, UTR, _age, _assign, _create, _linked, _open, _paid, _pay, _sessions, _tx, env,
)

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(not os.environ.get("SECURE_PG_DSN"),
                       reason="SECURE_PG_DSN not set (PostgreSQL required)"),
]


def _codes(responses):
    return sorted(r.status_code for r in responses)


async def _live(env):
    async with env.Session() as db:
        return list((await db.execute(select(SecurePaymentSession).where(
            SecurePaymentSession.status.in_(("ACTIVE", "PROOF_SUBMITTED"))))).scalars().all())


async def test_it_really_is_postgres(env):
    async with env.Session() as db:
        assert "PostgreSQL" in (await db.execute(text("select version()"))).scalar_one()


@pytest.mark.parametrize("attempt", range(3))
async def test_concurrent_identical_sends_make_one_link(env, attempt):
    req = await _create(env)
    results = await asyncio.gather(*[_assign(env, req) for _ in range(5)])
    assert _codes(results) == [200] * 5, [r.text for r in results]
    assert len(await _sessions(env, req)) == 1
    assert len({r.json()["secureLink"] for r in results}) == 1


@pytest.mark.parametrize("attempt", range(3))
async def test_concurrent_sends_of_different_accounts_leave_one_live_link(env, attempt):
    req = await _create(env)
    results = await asyncio.gather(_assign(env, req, "ACC1"), _assign(env, req, "ACC2"))
    assert _codes(results) == [200, 200], [r.text for r in results]
    live = await _live(env)
    assert len(live) == 1
    assert live[0].account_ref == (await _tx(env, req)).admin_ref


async def test_concurrent_retries_make_one_link(env, monkeypatch):
    from app.core.config import settings
    env.automation["on"] = True
    key = settings.SECURE_LINK_ENC_KEY
    monkeypatch.setattr(settings, "SECURE_LINK_ENC_KEY", "")
    req = await _create(env)
    monkeypatch.setattr(settings, "SECURE_LINK_ENC_KEY", key)
    results = await asyncio.gather(*[
        env.admin.post(f"/api/transactions/{req.txn}/retry-allocation") for _ in range(4)])
    assert _codes(results) == [200, 400, 400, 400], [r.text for r in results]
    assert len(await _sessions(env, req)) == 1


async def test_concurrent_deposits_cannot_exceed_one_accounts_capacity(env):
    async with env.Session() as db:
        for a in (await db.execute(select(AccountMaster))).scalars():
            a.bank_daily_credit_limit = 6000.0 if a.reference_number == "ACC1" else 0.0
        await db.commit()
    one, two = await _create(env, member="alpha"), await _create(env, member="beta")
    results = await asyncio.gather(_assign(env, one), _assign(env, two))
    codes = _codes(results)
    assert codes[0] == 200 and codes[1] >= 400, [r.text for r in results]
    assert len(await _live(env)) == 1


async def test_concurrent_first_openings_bind_exactly_one_device(env):
    req = await _linked(env)
    players = [env.client() for _ in range(5)]
    results = await asyncio.gather(*[
        p.post("/api/secure-payments/activate", json={"token": req.token}) for p in players])
    assert _codes(results) == [200, 403, 403, 403, 403], [r.text for r in results]
    s = (await _sessions(env, req))[0]
    assert s.opening_count == 1


async def test_concurrent_reopens_cannot_pass_the_cap(env):
    req = await _open(env, await _linked(env))
    await _age(env, req, opening_count=2, last_access_at=datetime.utcnow() - timedelta(minutes=2))
    results = await asyncio.gather(*[
        req.player.post("/api/secure-payments/activate", json={"token": req.token})
        for _ in range(5)])
    assert all(r.status_code == 200 for r in results), [r.text for r in results]
    # One of them is the third opening; the rest fall inside its refresh grace.
    assert sorted(r.json()["refreshed"] for r in results) == [False, True, True, True, True]
    assert (await _sessions(env, req))[0].opening_count == 3


async def test_concurrent_proof_submissions_are_taken_once(env):
    req = await _open(env, await _linked(env))
    results = await asyncio.gather(_pay(req), _pay(req), _pay(req))
    assert _codes(results) == [200, 409, 409], [r.text for r in results]


@pytest.mark.parametrize("attempt", range(4))
@pytest.mark.parametrize("rival", ["revoke", "cancel", "reissue"])
async def test_proof_races_have_one_winner_and_a_consistent_deposit(env, rival, attempt):
    req = await _open(env, await _linked(env))
    if rival == "revoke":
        other = env.admin.post(f"/api/transactions/{req.txn}/secure-link/revoke", json={})
    elif rival == "cancel":
        other = env.merchant.post(f"/api/transactions/{req.txn}/cancel", json={"reason": "x"})
    else:
        other = _assign(env, req, "ACC2")
    pair = [_pay(req), other] if attempt % 2 == 0 else [other, _pay(req)]
    results = await asyncio.gather(*pair)
    codes = _codes(results)
    assert codes[0] == 200 and codes[1] == 409, [r.text for r in results]
    tx, sessions = await _tx(env, req), await _sessions(env, req)
    paid = [s for s in sessions if s.status == "PROOF_SUBMITTED"]
    if paid:
        assert tx.status == TxStatus.SLIP_SUBMITTED and tx.cancelled_at is None
        assert len(await _live(env)) == 1
    elif rival == "cancel":
        assert tx.status == TxStatus.CANCELLED and not await _live(env)
    else:
        assert tx.status == TxStatus.ACCOUNT_SUBMITTED and sessions[0].status == "REVOKED"


@pytest.mark.parametrize("attempt", range(4))
async def test_approve_and_reject_cannot_both_win(env, attempt):
    req = await _paid(env)
    calls = [env.admin.post(f"/api/transactions/{req.txn}/done"),
             env.admin.post(f"/api/transactions/{req.txn}/reject", json={"reason": "no"})]
    results = await asyncio.gather(*(calls if attempt % 2 == 0 else calls[::-1]))
    assert _codes(results) == [200, 409], [r.text for r in results]
    tx, s = await _tx(env, req), (await _sessions(env, req))[0]
    assert (tx.status, s.status) in ((TxStatus.DEPOSITED, "COMPLETED"),
                                     (TxStatus.REJECTED, "REJECTED"))


async def test_assignment_and_cancel_race(env):
    for n in range(4):
        req = await _create(env, member=f"racer{n}")
        calls = [_assign(env, req),
                 env.merchant.post(f"/api/transactions/{req.txn}/cancel", json={"reason": "x"})]
        await asyncio.gather(*(calls if n % 2 == 0 else calls[::-1]))
        tx = await _tx(env, req)
        live = [s for s in await _sessions(env, req) if s.status == "ACTIVE"]
        assert tx.status == TxStatus.CANCELLED and not live, (tx.status, len(live))
