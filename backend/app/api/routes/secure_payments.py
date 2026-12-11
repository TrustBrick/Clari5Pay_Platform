"""Secure Payment Link endpoints.

Three audiences, three trust levels:

* **Merchant** (JWT) — creates a deposit + link and reads a REDACTED status view. Never bank
  details, proofs, UTR or tokens.
* **Player** (UNauthenticated) — opens the hosted page, is shown bank details on the bound device,
  submits a UTR + screenshot. Device binding + CSRF use self-contained cookies scoped to these
  endpoints; they do not touch the JWT auth system. Every player response is sent ``no-store``.
* **Admin** (JWT) — monitors links, the access timeline and proofs, revokes, and verifies.

The whole feature is gated by ``settings.secure_links_enabled`` so production stays inert until an
operator opts in (every endpoint 404s when off, so the surface simply does not exist).
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.deps import get_current_admin, get_current_user
from app.core.ratelimit import client_ip, rate_limit, rate_limit_user
from app.db.session import get_db
from app.models.models import (
    SecurePaymentAccess, SecurePaymentSession, Transaction, User, UserRole,
)
from app.schemas.schemas import (
    SecureAccountSelect, SecureLinkCreate, SecureProofSubmit, SecureReplace, SecureRevoke,
    SecureVerify,
)
from app.core.trusted_ip import get_client_ip as trusted_client_ip
from app.services import device_exclusion, secure_payments as svc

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


DEVICE_FP_HEADER = "X-Device-Fingerprint"
DEVICE_DP_HEADER = "X-Device-Profile"


def _no_store(resp: Response) -> None:
    resp.headers["Cache-Control"] = "no-store"
    resp.headers["Pragma"] = "no-cache"


async def _check_device_exclusion(
    request: Request, db: AsyncSession, session: SecurePaymentSession, endpoint: str,
) -> None:
    """Run the device exclusion check. Blocks with a generic 403 if the visitor's fingerprint
    matches a registered merchant device. Logs the event regardless of outcome.

    Missing fingerprint + merchant-IP match is an elevated risk signal: logged at WARNING
    with an urgent admin notification so it cannot be silently bypassed by stripping the header.
    """
    fp_hash = request.headers.get(DEVICE_FP_HEADER, "")
    dp_hash = request.headers.get(DEVICE_DP_HEADER, "")
    ip = trusted_client_ip(request)
    result = await device_exclusion.check_visitor(
        db, fingerprint_hash=fp_hash, ip=ip, session_merchant_id=session.merchant_id,
        device_profile_hash=dp_hash)
    if result.blocked:
        await svc.log_access(
            db, session, svc.EV_UNAUTH, success=False,
            ip=ip, user_agent=request.headers.get("user-agent"),
            detail=f"Device exclusion: {result.reason} (endpoint={endpoint})")
        await svc.notify_admins(
            db, f"Merchant device BLOCKED · Deposit {await svc._tx_ref(db, session)} · "
                f"Player {session.player_reference} · {result.reason}", "⚠️")
        await db.commit()
        raise HTTPException(status_code=403, detail="Access denied.")
    if result.device_profile_match:
        await svc.log_access(
            db, session, svc.EV_UNAUTH, success=True,
            ip=ip, user_agent=request.headers.get("user-agent"),
            detail=f"Device exclusion ELEVATED: device profile + IP match, different browser (endpoint={endpoint})")
        await svc.notify_admins(
            db, f"⚠️ ELEVATED risk · Deposit {await svc._tx_ref(db, session)} · "
                f"Player {session.player_reference} · Device profile + IP match merchant "
                f"(cross-browser detection: same hardware + network, different browser)", "⚠️")
    elif result.ip_match and result.fingerprint_missing:
        await svc.log_access(
            db, session, svc.EV_UNAUTH, success=True,
            ip=ip, user_agent=request.headers.get("user-agent"),
            detail=f"Device exclusion ELEVATED: IP match + missing fingerprint (endpoint={endpoint})")
        await svc.notify_admins(
            db, f"⚠️ ELEVATED risk · Deposit {await svc._tx_ref(db, session)} · "
                f"Player {session.player_reference} · IP matches merchant, fingerprint MISSING "
                f"(possible header stripping)", "⚠️")
    elif result.ip_match:
        await svc.log_access(
            db, session, svc.EV_UNAUTH, success=True,
            ip=ip, user_agent=request.headers.get("user-agent"),
            detail=f"Device exclusion IP risk signal (endpoint={endpoint})")


def _set_player_cookie(resp: Response, name: str, value: str, *, http_only: bool, ttl_minutes: int) -> None:
    resp.set_cookie(
        key=name, value=value, max_age=ttl_minutes * 60, path=COOKIE_PATH,
        httponly=http_only, secure=settings.SECURE_COOKIE_SECURE, samesite="strict",
    )


# ══════════════════════════════════════ MERCHANT ══════════════════════════════════════
def _merchant_creator(current_user: User = Depends(get_current_user)) -> User:
    """A MERCHANT who may raise deposits. Supervisors/Managers are approval-only and may not create
    (mirrors the deposit endpoint's checker rule)."""
    if current_user.role != UserRole.MERCHANT:
        raise HTTPException(status_code=403, detail="Merchant access required.")
    if str(current_user.merchant_role or "").upper() in ("SUPERVISOR", "MANAGER"):
        raise HTTPException(status_code=403,
                            detail="Supervisors and Managers cannot create payment links.")
    return current_user


@router.post("/create", dependencies=[
    Depends(require_enabled),
    Depends(rate_limit_user(settings.RL_DEPOSIT_PER_MIN, 60, "secure-create")),
])
async def create_link(
    data: SecureLinkCreate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(_merchant_creator),
):
    """Create a deposit REQUEST. No account is chosen and NO link is generated here — the request
    waits in the Admin's Secure Bank Distribution queue until an Admin selects the receiving account
    (see the admin select-account endpoint). Returns the redacted status view (link is null)."""
    try:
        res = await svc.create_session(
            db, merchant=current_user,
            player_reference=data.playerReference, amount=data.amount,
            max_openings=settings.SECURE_LINK_MAX_OPENINGS,
        )
    except svc.SecureLinkError as err:
        raise _raise(err)
    return svc.serialize_merchant(res.session, res.transaction)


@router.get("/mine", dependencies=[Depends(require_enabled)])
async def my_links(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """The merchant's own links — redacted (status + tracking only)."""
    if current_user.role != UserRole.MERCHANT:
        raise HTTPException(status_code=403, detail="Merchant access required.")
    rows = (await db.execute(
        select(SecurePaymentSession)
        .where(SecurePaymentSession.merchant_id == current_user.id)
        .order_by(SecurePaymentSession.id.desc())
        .limit(200)
    )).scalars().all()
    tx_ids = [r.transaction_id for r in rows]
    tx_map = {}
    if tx_ids:
        for t in (await db.execute(select(Transaction).where(Transaction.id.in_(tx_ids)))).scalars().all():
            tx_map[t.id] = t
    return [svc.serialize_merchant(r, tx_map.get(r.transaction_id)) for r in rows]


# ══════════════════════════════════════ PLAYER (unauthenticated) ══════════════════════════════════════
@router.get("/validate/{token}", dependencies=[
    Depends(require_enabled),
    Depends(rate_limit(120, 60, "secure-validate")),
])
async def validate_link(token: str, request: Request, response: Response, db: AsyncSession = Depends(get_db)):
    """Safe, idempotent state read. Does NOT bind a device or consume an opening (preview/refresh
    safe). No bank details. Device exclusion check runs here so a blocked merchant sees nothing."""
    _no_store(response)
    session = await svc.get_by_token(db, token)
    if session is not None:
        await _check_device_exclusion(request, db, session, "validate")
    try:
        return await svc.validate(db, token)
    except svc.SecureLinkError as err:
        raise _raise(err)


@router.post("/activate", dependencies=[
    Depends(require_enabled),
    Depends(rate_limit(60, 60, "secure-activate")),
])
async def activate_link(request: Request, response: Response, db: AsyncSession = Depends(get_db)):
    """Open the payment page: binds the device on first open and counts the opening (1..N). The raw
    token is read from the request BODY (never a query string), so it stays out of logs/referrers.
    Device exclusion check runs BEFORE activation so blocked attempts do not consume openings."""
    _no_store(response)
    body = await request.json()
    token = (body or {}).get("token")
    session = await svc.get_by_token(db, token)
    if session is not None:
        await _check_device_exclusion(request, db, session, "activate")
    try:
        res = await svc.activate(
            db, raw_token=token, device_cookie=request.cookies.get(DEVICE_COOKIE),
            ip=client_ip(request), user_agent=request.headers.get("user-agent"),
            grace_seconds=settings.SECURE_LINK_REFRESH_GRACE_SECONDS,
        )
    except svc.SecureLinkError as err:
        raise _raise(err)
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


@router.get("/details", dependencies=[Depends(require_enabled)])
async def get_details(request: Request, response: Response, token: str, db: AsyncSession = Depends(get_db)):
    """Return bank details to an activated, device-matched player. `no-store` so they are never
    cached. Device exclusion check runs BEFORE bank details are released."""
    _no_store(response)
    session = await svc.get_by_token(db, token)
    if session is not None:
        await _check_device_exclusion(request, db, session, "details")
    try:
        return await svc.release_details(
            db, raw_token=token, device_cookie=request.cookies.get(DEVICE_COOKIE),
            ip=client_ip(request), user_agent=request.headers.get("user-agent"),
        )
    except svc.SecureLinkError as err:
        raise _raise(err)


@router.post("/submit-proof", dependencies=[
    Depends(require_enabled),
    Depends(rate_limit(30, 60, "secure-proof")),
])
async def submit_proof(
    data: SecureProofSubmit, request: Request, response: Response, token: str,
    db: AsyncSession = Depends(get_db),
):
    """Player submits UTR + screenshot. Device exclusion check runs before proof acceptance."""
    _no_store(response)
    session = await svc.get_by_token(db, token)
    if session is not None:
        await _check_device_exclusion(request, db, session, "submit-proof")
    values = [p for p in ((data.proofs or []) + ([data.proof] if data.proof else [])) if p]
    try:
        return await svc.submit_proof(
            db, raw_token=token, device_cookie=request.cookies.get(DEVICE_COOKIE),
            csrf_header=request.headers.get(CSRF_HEADER),
            utr=data.utr, proof_values=values,
            ip=client_ip(request), user_agent=request.headers.get("user-agent"),
        )
    except svc.SecureLinkError as err:
        raise _raise(err)


# ══════════════════════════════════════ ADMIN ══════════════════════════════════════
async def _load(db: AsyncSession, session_id: int) -> SecurePaymentSession:
    s = (await db.execute(
        select(SecurePaymentSession).where(SecurePaymentSession.id == session_id)
    )).scalar_one_or_none()
    if s is None:
        raise HTTPException(status_code=404, detail="Secure payment link not found.")
    return s


@admin_router.get("", dependencies=[Depends(require_enabled)])
async def admin_list(
    db: AsyncSession = Depends(get_db),
    _admin: User = Depends(get_current_admin),
):
    """Sections A + B: every secure link with its deposit + link state. Sweeps expiry first."""
    await svc.sweep_expired(db)
    rows = (await db.execute(
        select(SecurePaymentSession).order_by(SecurePaymentSession.id.desc()).limit(500)
    )).scalars().all()
    tx_ids = [r.transaction_id for r in rows]
    tx_map = {}
    if tx_ids:
        for t in (await db.execute(select(Transaction).where(Transaction.id.in_(tx_ids)))).scalars().all():
            tx_map[t.id] = t
    return [svc.serialize_admin(r, tx_map.get(r.transaction_id), with_details=False) for r in rows]


@admin_router.get("/{session_id}", dependencies=[Depends(require_enabled)])
async def admin_detail(
    session_id: int,
    db: AsyncSession = Depends(get_db),
    _admin: User = Depends(get_current_admin),
):
    """Section D: full detail incl. bank snapshot, UTR and presigned proof URLs (admin-only)."""
    s = await _load(db, session_id)
    tx = (await db.execute(select(Transaction).where(Transaction.id == s.transaction_id))).scalar_one_or_none()
    return svc.serialize_admin(s, tx, with_details=True)


@admin_router.get("/{session_id}/activity", dependencies=[Depends(require_enabled)])
async def admin_activity(
    session_id: int,
    db: AsyncSession = Depends(get_db),
    _admin: User = Depends(get_current_admin),
):
    """Section C: the player access timeline, oldest → newest."""
    await _load(db, session_id)
    rows = (await db.execute(
        select(SecurePaymentAccess)
        .where(SecurePaymentAccess.session_id == session_id)
        .order_by(SecurePaymentAccess.id.asc())
    )).scalars().all()
    return [svc.serialize_activity(r) for r in rows]


@admin_router.get("/{session_id}/eligible-accounts", dependencies=[Depends(require_enabled)])
async def admin_eligible_accounts(
    session_id: int,
    db: AsyncSession = Depends(get_db),
    _admin: User = Depends(get_current_admin),
):
    """The receiving accounts the Admin may select for this request (with eligibility + masked
    numbers). Shown on the account-selection screen."""
    s = await _load(db, session_id)
    return await svc.list_eligible_accounts(db, s.amount)


@admin_router.post("/{session_id}/select-account", dependencies=[
    Depends(require_enabled),
    Depends(rate_limit_user(settings.RL_APPROVAL_PER_MIN, 60, "secure-select")),
])
async def admin_select_account(
    session_id: int, data: SecureAccountSelect,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(get_current_admin),
):
    """Admin selects the receiving account and GENERATES the secure link for a pending request.
    The session row is locked for the duration so two Admins cannot assign conflicting accounts."""
    from app.api.routes.system_logs import log_event, record_audit
    from app.models.models import Notification
    # Lock the row: the status check inside select_account then serializes concurrent selections.
    s = (await db.execute(
        select(SecurePaymentSession).where(SecurePaymentSession.id == session_id).with_for_update()
    )).scalar_one_or_none()
    if s is None:
        raise HTTPException(status_code=404, detail="Secure payment link not found.")
    try:
        await svc.select_account(db, s, account_ref=data.accountRef, admin=admin,
                                 ttl_minutes=settings.SECURE_LINK_TTL_MINUTES)
    except svc.SecureLinkError as err:
        raise _raise(err)
    await record_audit(db, "SECURE_ACCOUNT_SELECTED", actor=admin, entity_type="secure_link",
                       entity_id=s.id, new=data.accountRef)
    await log_event(db, "SECURE_LINK_GENERATED",
                    f"Secure link #{s.id} generated by {admin.name} (account {data.accountRef})", actor=admin)
    # Tell the merchant the link is ready (status only — never the account).
    db.add(Notification(user_id=s.merchant_id,
                        message=f"Your secure payment link for {s.player_reference} is ready to share.",
                        icon="🔗"))
    tx = (await db.execute(select(Transaction).where(Transaction.id == s.transaction_id))).scalar_one_or_none()
    return svc.serialize_admin(s, tx, with_details=True)


@admin_router.post("/{session_id}/replace", dependencies=[
    Depends(require_enabled),
    Depends(rate_limit_user(settings.RL_APPROVAL_PER_MIN, 60, "secure-replace")),
])
async def admin_replace(
    session_id: int, data: SecureReplace,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(get_current_admin),
):
    """Revoke a link and issue a replacement bound to a newly selected account. The original
    session + its access history are preserved; the new session is independent."""
    from app.api.routes.system_logs import log_event, record_audit
    from app.models.models import Notification
    s = (await db.execute(
        select(SecurePaymentSession).where(SecurePaymentSession.id == session_id).with_for_update()
    )).scalar_one_or_none()
    if s is None:
        raise HTTPException(status_code=404, detail="Secure payment link not found.")
    try:
        new_session, _ = await svc.replace(db, s, account_ref=data.accountRef, admin=admin,
                                           reason=data.reason, ttl_minutes=settings.SECURE_LINK_TTL_MINUTES)
    except svc.SecureLinkError as err:
        raise _raise(err)
    await record_audit(db, "SECURE_LINK_REPLACED", actor=admin, entity_type="secure_link",
                       entity_id=s.id, new=f"-> #{new_session.id} ({data.accountRef})", reason=data.reason)
    await log_event(db, "SECURE_LINK_REPLACED",
                    f"Secure link #{s.id} replaced by #{new_session.id} ({admin.name})", actor=admin)
    db.add(Notification(user_id=new_session.merchant_id,
                        message=f"Your secure payment link for {new_session.player_reference} was reissued.",
                        icon="🔗"))
    tx = (await db.execute(select(Transaction).where(Transaction.id == new_session.transaction_id))).scalar_one_or_none()
    return svc.serialize_admin(new_session, tx, with_details=True)


@admin_router.post("/{session_id}/revoke", dependencies=[
    Depends(require_enabled),
    Depends(rate_limit_user(settings.RL_APPROVAL_PER_MIN, 60, "secure-revoke")),
])
async def admin_revoke(
    session_id: int, data: SecureRevoke,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(get_current_admin),
):
    from app.api.routes.system_logs import log_event, record_audit
    from app.models.models import Notification
    s = await _load(db, session_id)
    await svc.revoke(db, s, by=admin.name, reason=data.reason)
    await record_audit(db, "SECURE_LINK_REVOKED", actor=admin, entity_type="secure_link",
                       entity_id=s.id, reason=data.reason)
    await log_event(db, "SECURE_LINK_REVOKED",
                    f"Secure link #{s.id} revoked by {admin.name}", actor=admin)
    # Merchant sees status only.
    db.add(Notification(user_id=s.merchant_id,
                        message=f"Your secure payment link for {s.player_reference} was revoked.",
                        icon="🔗"))
    return svc.serialize_admin(s, None, with_details=False)


@admin_router.post("/{session_id}/verify", dependencies=[
    Depends(require_enabled),
    Depends(rate_limit_user(settings.RL_APPROVAL_PER_MIN, 60, "secure-verify")),
])
async def admin_verify(
    session_id: int, data: SecureVerify,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(get_current_admin),
):
    """Section D: approve → deposit DEPOSITED; reject → deposit REJECTED (remark mandatory).
    Merchant is notified with status only."""
    from app.api.routes.system_logs import log_event, record_audit
    from app.models.models import Notification
    s = await _load(db, session_id)
    try:
        await svc.verify(db, s, decision=data.decision, remark=data.remark, actor=admin)
    except svc.SecureLinkError as err:
        raise _raise(err)
    decision = (data.decision or "").lower()
    action = "SECURE_DEPOSIT_APPROVED" if decision == "approve" else "SECURE_DEPOSIT_REJECTED"
    await record_audit(db, action, actor=admin, entity_type="secure_link", entity_id=s.id,
                       new=s.status, reason=data.remark)
    await log_event(db, action, f"Secure link #{s.id} {decision} by {admin.name}", actor=admin)
    verb = "approved and credited" if decision == "approve" else "rejected"
    db.add(Notification(user_id=s.merchant_id,
                        message=f"Your secure deposit for {s.player_reference} was {verb}.",
                        icon="✓" if decision == "approve" else "✕"))
    tx = (await db.execute(select(Transaction).where(Transaction.id == s.transaction_id))).scalar_one_or_none()
    # On approval the deposit is credited to the Admin-selected account — run the same Highest-Credit
    # breach check the normal deposit-completion path uses (reads tx.admin_ref; no Request needed).
    if decision == "approve" and tx is not None:
        from app.api.routes.transactions import _track_account_credit
        await _track_account_credit(db, tx, admin, None)
    return svc.serialize_admin(s, tx, with_details=True)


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
