"""Merchant Device Exclusion — crypto + DB logic for Secure Payment Links hardening.

A browser that has ever authenticated as a Merchant/Admin/Super Admin must be refused the
player-side secure-link endpoints on that same device, even after logout, so a merchant cannot
open their own player's payment link on the same machine they manage deposits from.

Deliberately framework-agnostic (no FastAPI ``Request``/``Response`` imports) so the crypto and DB
logic here is unit-testable with plain values; the HTTP cookie plumbing lives in the route layer.

Important limitation (documented, not hidden): this identifies a BROWSER PROFILE, not a physical
device. Incognito/private windows, a different browser, or a cleared-cookie jar on the SAME laptop
all present as an unregistered device and are NOT blocked — there is no reliable, non-invasive way
to fingerprint a physical machine from a web request, and this feature does not attempt to. Within
its stated scope — the ordinary case of a merchant re-opening a link in the same browser they just
used to manage deposits — it is effective; it is not a guarantee against a deliberately evasive
merchant.
"""
from __future__ import annotations

import hashlib
import secrets
from dataclasses import dataclass
from datetime import datetime
from typing import Optional

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.models import MerchantDevice

# Namespaces this lock from any other use of the same 64-bit advisory-lock keyspace (Postgres has
# only one global advisory-lock namespace per database, shared by every feature that uses one).
_ADVISORY_LOCK_NAMESPACE = 0x6D645F7265670000  # arbitrary, stable, "md_reg" in hex-ish


async def _try_lock_registration(db: AsyncSession, user_id: int) -> bool:
    """Best-effort, non-blocking per-user lock for the duration of this request's transaction
    (released automatically on commit/rollback — see pg_try_advisory_xact_lock). Only meaningful on
    Postgres; a no-op (always "acquired") elsewhere, e.g. the sqlite test suite, where this race
    cannot occur within one connection anyway."""
    bind = getattr(db, "bind", None)
    if bind is None or bind.dialect.name != "postgresql":
        return True
    key = _ADVISORY_LOCK_NAMESPACE ^ (user_id & 0xFFFFFFFF)
    row = (await db.execute(text("SELECT pg_try_advisory_xact_lock(:key)"), {"key": key})).scalar()
    return bool(row)

COOKIE_NAME = "md_reg"

# 32 random bytes (secrets.token_urlsafe over-allocates slightly) -> ~43 url-safe chars of entropy.
_MARKER_BYTES = 32


def new_marker() -> str:
    """A fresh, crypto-random device marker. Never derived from anything client-supplied."""
    return secrets.token_urlsafe(_MARKER_BYTES)


def hash_marker(raw: str) -> str:
    """The only form of the marker ever persisted."""
    return hashlib.sha256((raw or "").encode("utf-8")).hexdigest()


@dataclass
class RegisterResult:
    # Set only when a NEW marker was minted (first registration for this browser profile) — the
    # caller must set the cookie. None means the existing cookie's marker was reused: no Set-Cookie.
    issued_marker: Optional[str]


async def register(
    db: AsyncSession, *, existing_marker: Optional[str], user_id: int,
    now: Optional[datetime] = None,
) -> RegisterResult:
    """Register this browser profile as a merchant/admin device.

    If ``existing_marker`` already names a known row, the row is reused as-is: ``user_id`` and
    ``last_seen_at`` are refreshed but the marker itself is NEVER rotated, so the exclusion is
    stable across repeat logins (including after a logout) from the same browser. Only when no
    existing row matches is a brand-new marker minted and a new row created.

    Minting is additionally guarded by a non-blocking, per-user Postgres advisory lock. Several
    truly cookie-less concurrent requests from the SAME freshly-authenticated browser (e.g. a
    dashboard's parallel page-load calls, each racing the others' Set-Cookie round-trip) cannot be
    told apart from several different browsers by the server — there is no way to deduplicate that
    with certainty. What the lock DOES prevent is each of them minting its OWN row: only the request
    that wins the lock mints and gets a cookie; the rest return as a safe no-op and simply register
    on their own next request, by which point the browser almost always already holds the winner's
    cookie. Pure hygiene (fewer orphaned rows) — no change in blocking behavior either way.
    """
    now = now or datetime.utcnow()
    if existing_marker:
        existing_hash = hash_marker(existing_marker)
        row = (await db.execute(
            select(MerchantDevice).where(MerchantDevice.device_hash == existing_hash)
        )).scalar_one_or_none()
        if row is not None:
            row.user_id = user_id
            row.last_seen_at = now
            return RegisterResult(issued_marker=None)

    if not await _try_lock_registration(db, user_id):
        return RegisterResult(issued_marker=None)

    raw = new_marker()
    db.add(MerchantDevice(
        device_hash=hash_marker(raw), user_id=user_id, created_at=now, last_seen_at=now,
    ))
    await db.flush()
    return RegisterResult(issued_marker=raw)


async def is_registered(db: AsyncSession, raw_marker: Optional[str]) -> bool:
    """Whether the browser presenting ``raw_marker`` is a known merchant/admin device."""
    if not raw_marker:
        return False
    row = (await db.execute(
        select(MerchantDevice.id).where(MerchantDevice.device_hash == hash_marker(raw_marker))
    )).first()
    return row is not None
