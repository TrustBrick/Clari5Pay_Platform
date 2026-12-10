"""Secure Payment Link endpoints: the player's hosted page and the Admin's read-only monitor.

* **Player** (UNauthenticated) — opens the hosted page, is shown bank details on the bound device,
  submits a UTR + screenshot. The bearer token travels ONLY in request bodies, never in a URL path
  or query string, so it cannot reach access logs. Device binding + CSRF use self-contained cookies
  scoped to these endpoints; they do not touch the JWT auth system. Every response is ``no-store``.
* **Admin monitor** (JWT) — GET only: link status, access timeline, openings, device, expiry,
  revocation and proof submission. Nothing here changes anything.

There is deliberately no merchant surface and no way to create, assign, verify, revoke or reissue
here: links are generated when an account is assigned to an ordinary deposit, and every action on
them happens in the normal transaction workflow (api/routes/transactions).

The whole feature is gated by ``settings.secure_links_enabled`` so production stays inert until an
operator opts in (every endpoint 404s when off, so the surface simply does not exist).
"""
from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import merchant_device as mdev
from app.core.config import settings
from app.core.deps import get_current_admin
from app.core.ratelimit import client_ip, rate_limit
from app.db.session import get_db
from app.models.models import SecurePaymentAccess, SecurePaymentSession, Transaction, User
from app.schemas.schemas import SecureProofSubmit, SecureToken
from app.services import secure_payments as svc

router = APIRouter(prefix="/api/secure-payments", tags=["secure-payments"])
admin_router = APIRouter(prefix="/api/admin/secure-payments", tags=["secure-payments-admin"])

# Cookie + header names (scoped to these endpoints; independent of the JWT session).
DEVICE_COOKIE = "sp_device"
CSRF_COOKIE = "sp_csrf"
CSRF_HEADER = "X-CSRF-Token"
COOKIE_PATH = "/api/secure-payments"


# ── Gating + error mapping ─────────────────────────────────────────────────────────────────────
def require_enabled() -> None:
    if not settings.secure_links_enabled:
        # 404 (not 403) so a disabled stack does not even advertise the feature's existence.
        raise HTTPException(status_code=404, detail="Not found.")


def _raise(err: svc.SecureLinkError) -> "HTTPException":
    return HTTPException(status_code=err.status_code, detail=err.message)


def _no_store(resp: Response) -> None:
    resp.headers["Cache-Control"] = "no-store"
    resp.headers["Pragma"] = "no-cache"


def _merchant_signals(request: Request) -> tuple[Optional[str], Optional[str]]:
    """The two signals that identify a merchant/admin device making a player-side request: the
    long-lived registration cookie, and (for a merchant/admin who is still logged in on this same
    device, even with no cookie) the bearer token of their OWN separate JWT session. Neither is
    ever logged or echoed back."""
    return request.cookies.get(mdev.COOKIE_NAME), request.headers.get("authorization")


async def _deny(db: AsyncSession, err: svc.SecureLinkError) -> HTTPException:
    """Persist what the refusal recorded (access-log row, Admin alert, expiry) BEFORE the error is
    raised: ``get_db`` rolls the request back on any exception, which would otherwise discard it."""
    await db.commit()
    return _raise(err)


def _set_player_cookie(resp: Response, name: str, value: str, *, http_only: bool, ttl_minutes: int) -> None:
    resp.set_cookie(
        key=name, value=value, max_age=ttl_minutes * 60, path=COOKIE_PATH,
        httponly=http_only, secure=settings.SECURE_COOKIE_SECURE, samesite="strict",
    )


# ══════════════════════════════════════ PLAYER (unauthenticated) ══════════════════════════════════════
@router.post("/validate", dependencies=[
    Depends(require_enabled),
    Depends(rate_limit(120, 60, "secure-validate")),
])
async def validate_link(
    data: SecureToken, request: Request, response: Response, db: AsyncSession = Depends(get_db),
):
    """Safe, idempotent state read. Does NOT bind a device or consume an opening (preview/refresh
    safe). No bank details."""
    _no_store(response)
    marker, auth_header = _merchant_signals(request)
    try:
        return await svc.validate(db, data.token, merchant_marker=marker, auth_header=auth_header)
    except svc.SecureLinkError as err:
        raise await _deny(db, err)


@router.post("/activate", dependencies=[
    Depends(require_enabled),
    Depends(rate_limit(60, 60, "secure-activate")),
])
async def activate_link(request: Request, response: Response, db: AsyncSession = Depends(get_db)):
    """Open the payment page: binds the device on first open and counts the opening (1..N). The raw
    token is read from the request BODY (never a query string), so it stays out of logs/referrers."""
    _no_store(response)
    body = await request.json()
    token = (body or {}).get("token")
    marker, auth_header = _merchant_signals(request)
    try:
        res = await svc.activate(
            db, raw_token=token, device_cookie=request.cookies.get(DEVICE_COOKIE),
            ip=client_ip(request), user_agent=request.headers.get("user-agent"),
            grace_seconds=settings.SECURE_LINK_REFRESH_GRACE_SECONDS,
            merchant_marker=marker, auth_header=auth_header,
        )
    except svc.SecureLinkError as err:
        raise await _deny(db, err)
    # A brand-new binding issues the device cookie (HttpOnly) + the CSRF cookie (readable).
    if res.device_secret:
        _set_player_cookie(response, DEVICE_COOKIE, res.device_secret,
                           http_only=True, ttl_minutes=settings.SECURE_LINK_TTL_MINUTES)
        _set_player_cookie(response, CSRF_COOKIE, res.csrf_token,
                           http_only=False, ttl_minutes=settings.SECURE_LINK_TTL_MINUTES)
    return {
        "openingNumber": res.opening_number,
        "maxOpenings": res.session.max_openings,
        "refreshed": res.refreshed,
        "csrfToken": res.csrf_token,
        "status": res.session.status,
    }


@router.post("/details", dependencies=[
    Depends(require_enabled),
    Depends(rate_limit(60, 60, "secure-details")),
])
async def get_details(
    data: SecureToken, request: Request, response: Response, db: AsyncSession = Depends(get_db),
):
    """Return bank details to an activated, device-matched player. `no-store` so they are never
    cached. The device cookie is the real authorization."""
    _no_store(response)
    marker, auth_header = _merchant_signals(request)
    try:
        return await svc.release_details(
            db, raw_token=data.token, device_cookie=request.cookies.get(DEVICE_COOKIE),
            ip=client_ip(request), user_agent=request.headers.get("user-agent"),
            merchant_marker=marker, auth_header=auth_header,
        )
    except svc.SecureLinkError as err:
        raise await _deny(db, err)


@router.post("/submit-proof", dependencies=[
    Depends(require_enabled),
    Depends(rate_limit(30, 60, "secure-proof")),
])
async def submit_proof(
    data: SecureProofSubmit, request: Request, response: Response,
    db: AsyncSession = Depends(get_db),
):
    """Player submits UTR + screenshot. Requires the device cookie AND a matching CSRF header."""
    _no_store(response)
    values = [p for p in ((data.proofs or []) + ([data.proof] if data.proof else [])) if p]
    marker, auth_header = _merchant_signals(request)
    try:
        return await svc.submit_proof(
            db, raw_token=data.token, device_cookie=request.cookies.get(DEVICE_COOKIE),
            csrf_header=request.headers.get(CSRF_HEADER),
            utr=data.utr, proof_values=values,
            ip=client_ip(request), user_agent=request.headers.get("user-agent"),
            merchant_marker=marker, auth_header=auth_header,
        )
    except svc.SecureLinkError as err:
        raise await _deny(db, err)


# ══════════════════════════════════ ADMIN MONITOR (read-only) ══════════════════════════════════
async def _load(db: AsyncSession, session_id: int) -> SecurePaymentSession:
    s = (await db.execute(
        select(SecurePaymentSession).where(SecurePaymentSession.id == session_id)
    )).scalar_one_or_none()
    if s is None:
        raise HTTPException(status_code=404, detail="Secure payment link not found.")
    return s


@admin_router.get("", dependencies=[Depends(require_enabled)])
async def admin_list(
    response: Response,
    limit: int = 100,
    offset: int = 0,
    db: AsyncSession = Depends(get_db),
    _admin: User = Depends(get_current_admin),
):
    """A page of secure links, newest first, with deposit + link state. Sweeps expiry first. The
    ``limit`` is clamped to 1..500 and ``offset`` to >= 0 so an API client cannot spin an unbounded
    scan from the monitor."""
    _no_store(response)
    await svc.sweep_expired(db)
    limit = max(1, min(int(limit or 100), 500))
    offset = max(0, int(offset or 0))
    rows = (await db.execute(
        select(SecurePaymentSession).order_by(SecurePaymentSession.id.desc())
        .offset(offset).limit(limit)
    )).scalars().all()
    tx_ids = [r.transaction_id for r in rows]
    tx_map = {}
    if tx_ids:
        for t in (await db.execute(select(Transaction).where(Transaction.id.in_(tx_ids)))).scalars().all():
            tx_map[t.id] = t
    newest = await svc.newest_sessions(db, tx_ids)
    return [svc.serialize_admin(r, tx_map.get(r.transaction_id), with_details=False,
                                newest=newest.get(r.transaction_id) is r) for r in rows]


@admin_router.get("/feed/notifications", dependencies=[Depends(require_enabled)])
async def admin_notifications(
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(get_current_admin),
):
    """The calling Admin's persisted secure-link notifications (so missed events survive a
    reconnect). Thin filter over the shared Notification store."""
    from app.models.models import Notification
    rows = (await db.execute(
        select(Notification)
        .where(Notification.user_id == admin.id, Notification.icon.in_(["🔗", "🔓", "📎", "⚠️", "⌛"]))
        .order_by(Notification.created_at.desc())
        .limit(100)
    )).scalars().all()
    return [{
        "id": n.id, "message": n.message, "icon": n.icon, "read": n.read,
        "createdAt": (n.created_at.isoformat() + "Z") if n.created_at else None,
    } for n in rows]


@admin_router.get("/{session_id}", dependencies=[Depends(require_enabled)])
async def admin_detail(
    session_id: int,
    response: Response,
    db: AsyncSession = Depends(get_db),
    _admin: User = Depends(get_current_admin),
):
    """Full detail incl. bank snapshot, UTR and presigned proof URLs (Admin only)."""
    _no_store(response)
    s = await _load(db, session_id)
    tx = (await db.execute(select(Transaction).where(Transaction.id == s.transaction_id))).scalar_one_or_none()
    return svc.serialize_admin(s, tx, with_details=True, newest=await svc.is_newest(db, s))


@admin_router.get("/{session_id}/activity", dependencies=[Depends(require_enabled)])
async def admin_activity(
    session_id: int,
    db: AsyncSession = Depends(get_db),
    _admin: User = Depends(get_current_admin),
):
    """The player access timeline, oldest → newest."""
    await _load(db, session_id)
    rows = (await db.execute(
        select(SecurePaymentAccess)
        .where(SecurePaymentAccess.session_id == session_id)
        .order_by(SecurePaymentAccess.id.asc())
    )).scalars().all()
    return [svc.serialize_activity(r) for r in rows]
