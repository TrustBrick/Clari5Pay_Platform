"""Secure Payment Link state machine — the one place that decides what a player may do.

A secure link is bound 1:1 to a DEPOSIT_REQUEST transaction. The merchant creating it never sees
bank details or proofs; the PLAYER opens the link, is shown the receiving account on a hosted page
(device-bound, capped openings, TTL validity), and submits a UTR + screenshot. An Admin then
manually verifies it. Every rule here is enforced server-side; the hosted page is only a view.

Design points worth stating:

* **Bank details live on the session, not the transaction.** `account_snapshot` is returned only
  to the player (after activation) and to Admins — never through any merchant-facing serializer —
  which is what makes "the merchant never sees bank details" a property of the data model rather
  than of remembering to redact in every endpoint.
* **An opening is a payment-page ACTIVATION on the bound device, not an HTTP GET.** `validate` is
  a safe read that never counts (so link previews and refreshes of the status page don't burn an
  opening). Counting happens only in `activate`, under a row lock, with a refresh-debounce window
  so a genuine page refresh reuses the current opening instead of consuming a new one.
* **Terminal states reject everything.** Once expired, revoked, completed, rejected, or once proof
  has been submitted, no further bank-detail access is possible.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import proofs as proofs_mod
from app.core import secure_links as sl
from app.core import storage
from app.core.config import settings
from app.models.models import (
    AccountMaster, SecurePaymentAccess, SecurePaymentSession, Transaction, TxStatus, TxType,
    User, UserRole,
)
from app.services import presence

# ── Status vocabulary ────────────────────────────────────────────────────────────────────────
PENDING_ACCOUNT = "PENDING_ACCOUNT"   # awaiting the Admin's receiving-account selection; no link yet
ACTIVE = "ACTIVE"
PROOF_SUBMITTED = "PROOF_SUBMITTED"
EXPIRED = "EXPIRED"
REVOKED = "REVOKED"
COMPLETED = "COMPLETED"
REJECTED = "REJECTED"

# States in which no bank-detail access (validate/activate/details) may proceed.
TERMINAL = {EXPIRED, REVOKED, COMPLETED, REJECTED, PROOF_SUBMITTED}

# Access-log event types.
EV_REQUEST = "REQUEST_CREATED"
EV_ACCOUNT = "ACCOUNT_SELECTED"
EV_GENERATED = "LINK_GENERATED"
EV_OPENED = "LINK_OPENED"
EV_PAGE = "PAGE_ACCESSED"
EV_BANK = "BANK_DETAILS_DISPLAYED"
EV_PROOF = "PROOF_SUBMITTED"
EV_EXPIRED = "LINK_EXPIRED"
EV_REVOKED = "LINK_REVOKED"
EV_REPLACED = "LINK_REPLACED"
EV_UNAUTH = "UNAUTHORIZED_ACCESS"

_EVENT_LABEL = {
    EV_REQUEST: "Deposit request created",
    EV_ACCOUNT: "Receiving account selected by Admin",
    EV_GENERATED: "Secure link generated",
    EV_OPENED: "Link opened",
    EV_PAGE: "Payment page accessed",
    EV_BANK: "Bank details displayed",
    EV_PROOF: "Payment proof submitted",
    EV_EXPIRED: "Link expired",
    EV_REVOKED: "Link revoked",
    EV_REPLACED: "Link replaced",
    EV_UNAUTH: "Unauthorized access attempt",
}


class SecureLinkError(Exception):
    """A player-side rejection carrying the HTTP status and a safe, non-leaking message."""

    def __init__(self, status_code: int, code: str, message: str):
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message


# ── Access logging ─────────────────────────────────────────────────────────────────────────────
async def log_access(
    db: AsyncSession, session: SecurePaymentSession, event_type: str, *,
    success: bool = True, opening_number: Optional[int] = None,
    ip: Optional[str] = None, user_agent: Optional[str] = None, detail: Optional[str] = None,
) -> None:
    """Append one access-log row. Never raises on a logging problem — tracking must not break the
    player flow — but the caller's own DB transaction still owns the row."""
    db.add(SecurePaymentAccess(
        session_id=session.id,
        transaction_id=session.transaction_id,
        merchant_id=session.merchant_id,
        event_type=event_type,
        opening_number=opening_number,
        success=success,
        ip_address=(ip or "")[:64] or None,
        user_agent=user_agent,
        detail=(detail or "")[:255] or None,
    ))


# ── Admin notification fan-out ──────────────────────────────────────────────────────────────────
async def notify_admins(db: AsyncSession, message: str, icon: str = "🔗") -> None:
    """Persist a notification to EVERY active Admin and Super Admin. The header bell polls, so the
    alert appears without a page refresh, and because it is persisted a reconnecting Admin still
    sees events they missed while away."""
    from app.models.models import Notification
    rows = (await db.execute(
        select(User.id).where(
            User.role.in_([UserRole.ADMIN, UserRole.SUPER_ADMIN]),
            User.active == True,  # noqa: E712
        )
    )).scalars().all()
    for uid in rows:
        db.add(Notification(user_id=uid, message=message, icon=icon))


# ── Create (merchant: deposit request only — NO account, NO link yet) ──────────────────────────
@dataclass
class CreateResult:
    session: SecurePaymentSession
    transaction: Transaction


async def create_session(
    db: AsyncSession, *, merchant: User, player_reference: str, amount: float,
    max_openings: int,
) -> CreateResult:
    """Create the deposit transaction + a PENDING_ACCOUNT session.

    No receiving account is chosen and NO link is generated here: an Admin must select the account
    first (see :func:`select_account`). The merchant only supplies the player reference and amount.
    """
    # Lazy imports to avoid a circular import (transactions/deposit_allocation import services).
    from app.api.routes.transactions import _next_ref, _ist_now

    player_reference = (player_reference or "").strip()
    if not player_reference:
        raise SecureLinkError(400, "bad_request", "A player reference is required.")
    if amount is None or amount < 1:
        raise SecureLinkError(400, "bad_request", "Amount must be greater than 0.")

    now = _ist_now()
    tx = Transaction(
        ref="TEMP",
        type=TxType.DEPOSIT_REQUEST,
        amount=amount,
        status=TxStatus.ACCOUNT_REQUESTED,
        merchant_id=merchant.id,
        merchant_name=merchant.name,
        tx_date=now.date(),
        tx_time=now.strftime("%H:%M:%S"),
        deposit_type="SECURE_LINK",
        member_name=player_reference,
        member_id=player_reference,
        creator_username=merchant.username,
        creator_role=merchant.merchant_role,
        agent_code=merchant.merchant_code,
    )
    db.add(tx)
    await db.flush()
    tx.ref = await _next_ref(db, "DEP", merchant.pay_in)

    session = SecurePaymentSession(
        transaction_id=tx.id,
        merchant_id=merchant.id,
        player_reference=player_reference,
        amount=amount,
        token_hash=None,
        status=PENDING_ACCOUNT,
        opening_count=0,
        max_openings=max_openings,
        created_at=datetime.utcnow(),
        expires_at=None,
    )
    db.add(session)
    await db.flush()
    await log_access(db, session, EV_REQUEST, detail=f"Deposit request for {player_reference}")
    await notify_admins(
        db, f"Secure deposit request awaiting account selection · {tx.ref} · "
            f"{tx.merchant_name} · Player {player_reference} · ₹{amount:,.0f}", "🏦")
    return CreateResult(session=session, transaction=tx)


# ── Eligible receiving accounts (Admin selection list) ───────────────────────────────────────
def _snapshot(account: AccountMaster) -> dict:
    return {
        "bankName": account.bank_name,
        "accountName": account.account_name,
        "accountNumber": account.account_number,
        "ifsc": account.ifsc_code,
        "branch": account.branch,
        "accountType": getattr(account.account_type, "value", str(account.account_type)),
        "accountRef": account.reference_number,
    }


async def list_eligible_accounts(db: AsyncSession, amount: float) -> list[dict]:
    """Receiving accounts an Admin may choose for a request of ``amount``. Each row reports whether
    it is eligible (ACTIVE with enough remaining daily credit) and, if not, why — so the Admin sees
    the full picture and the UI can disable the ineligible ones. Account numbers are masked."""
    from app.services import deposit_allocation as alloc
    accounts = (await db.execute(select(AccountMaster).order_by(AccountMaster.id))).scalars().all()
    used = await alloc.credit_used_today(db, [a.reference_number for a in accounts])
    out = []
    for a in accounts:
        active = (a.status or "").upper() == "ACTIVE"
        remaining = alloc.remaining_credit(a, used.get(a.reference_number, 0.0))
        eligible = active and remaining >= alloc._money(amount)
        reason = "" if eligible else ("Account is not active" if not active
                                      else f"Insufficient remaining daily credit (₹{remaining:,.0f})")
        out.append({
            "accountRef": a.reference_number,
            "bankName": a.bank_name,
            "accountName": a.account_name,
            "accountNumberMasked": _mask(a.account_number),
            "ifsc": a.ifsc_code,
            "status": a.status,
            "remainingCredit": remaining,
            "eligible": eligible,
            "reason": reason,
        })
    return out


def _mask(acc: str | None) -> str:
    s = (acc or "").strip()
    return ("•" * max(0, len(s) - 4) + s[-4:]) if len(s) > 4 else s


async def _validate_account(db: AsyncSession, account_ref: str, amount: float) -> AccountMaster:
    """Load and validate the Admin-selected account: it must exist, be ACTIVE and have enough
    remaining daily credit for the amount. Raises SecureLinkError otherwise.

    The account row is taken under a ``SELECT ... FOR UPDATE`` lock so that two Admins selecting the
    SAME account for different requests at the same time serialize here: the second reads the first's
    reservation in ``credit_used_today`` (the deposit is already tagged with ``admin_ref``) and is
    refused if the remaining capacity no longer covers the amount. The lock is a no-op on SQLite and
    honoured on PostgreSQL. Atomic capacity reservation, not a read-then-write race.
    """
    from app.services import deposit_allocation as alloc
    ref = (account_ref or "").strip()
    if not ref:
        raise SecureLinkError(400, "bad_request", "Select a receiving account.")
    account = (await db.execute(
        select(AccountMaster).where(AccountMaster.reference_number == ref).with_for_update()
    )).scalar_one_or_none()
    if account is None:
        raise SecureLinkError(404, "no_account", "The selected account was not found.")
    if (account.status or "").upper() != "ACTIVE":
        raise SecureLinkError(409, "account_inactive", "The selected account is not active.")
    used = (await alloc.credit_used_today(db, [ref])).get(ref, 0.0)
    if alloc.remaining_credit(account, used) < alloc._money(amount):
        raise SecureLinkError(
            409, "account_capacity",
            "The selected account does not have enough remaining daily credit for this amount.")
    return account


# ── Admin: select the account + generate the link ──────────────────────────────────────────────
async def select_account(
    db: AsyncSession, session: SecurePaymentSession, *, account_ref: str, admin: User,
    ttl_minutes: int,
) -> str:
    """Bind the Admin-selected account to a PENDING_ACCOUNT session and generate the secure link.
    MUST be called with the session row locked. Returns the raw link token (used to build the URL).

    The session must still be PENDING_ACCOUNT — the status check under the lock is what stops two
    Admins assigning conflicting accounts: the second finds it already ACTIVE and is rejected.
    """
    if session.status != PENDING_ACCOUNT:
        raise SecureLinkError(
            409, "already_selected",
            "An account has already been selected for this request. Revoke and replace it instead.")
    account = await _validate_account(db, account_ref, session.amount)

    raw_token = sl.new_token()
    session.account_ref = account.reference_number
    session.account_snapshot = json.dumps(_snapshot(account))
    session.token_hash = sl.hash_value(raw_token)
    # Store the recoverable copy SEALED at rest; the hash above stays the authoritative lookup key.
    session.link_token = sl.encrypt_token(raw_token)
    session.status = ACTIVE
    session.created_at = datetime.utcnow()
    session.expires_at = datetime.utcnow() + timedelta(minutes=ttl_minutes)
    # Also stamp the receiving account on the transaction's own allocation fields (admin-visible,
    # NOT merchant-visible — the merchant serializer never returns them for a SECURE_LINK row).
    tx = await _tx(db, session)
    if tx is not None:
        tx.admin_ref = account.reference_number
        tx.approved_by = admin.name
        # Restore the deposit to its awaiting-payment state (a prior revoke during a replace may
        # have cancelled it); never override a finalised deposit.
        if tx.status not in (TxStatus.DEPOSITED, TxStatus.REJECTED):
            tx.status = TxStatus.ACCOUNT_REQUESTED
    await log_access(db, session, EV_ACCOUNT, detail=f"{account.reference_number} · {account.bank_name}")
    await log_access(db, session, EV_GENERATED, detail=f"Link generated for {session.player_reference}")
    return raw_token


async def replace(
    db: AsyncSession, old_session: SecurePaymentSession, *, account_ref: str, admin: User,
    reason: str | None, ttl_minutes: int,
) -> tuple[SecurePaymentSession, str]:
    """Revoke ``old_session`` and create a fresh session for the SAME deposit with a newly selected
    account. The original session and its access log are preserved (separate audit histories);
    the new session gets its own token, device binding and opening counter."""
    if old_session.status in (COMPLETED, REJECTED):
        raise SecureLinkError(409, "terminal", "This deposit is already finalised.")
    await revoke(db, old_session, by=admin.name, reason=reason or "replaced by a new link")
    await log_access(db, old_session, EV_REPLACED, detail=(reason or "superseded")[:255])
    new_session = SecurePaymentSession(
        transaction_id=old_session.transaction_id,
        merchant_id=old_session.merchant_id,
        player_reference=old_session.player_reference,
        amount=old_session.amount,
        token_hash=None,
        status=PENDING_ACCOUNT,
        opening_count=0,
        max_openings=old_session.max_openings,
        created_at=datetime.utcnow(),
        expires_at=None,
    )
    db.add(new_session)
    await db.flush()
    raw_token = await select_account(db, new_session, account_ref=account_ref, admin=admin,
                                     ttl_minutes=ttl_minutes)
    return new_session, raw_token


# ── Lookup + expiry sweep ───────────────────────────────────────────────────────────────────────
async def get_by_token(
    db: AsyncSession, raw_token: str, *, lock: bool = False,
) -> Optional[SecurePaymentSession]:
    """Look a session up by its RAW token (hashed here). `lock=True` takes a row lock
    (``SELECT ... FOR UPDATE``) so concurrent activations serialize and cannot bypass the opening
    cap. The lock is a no-op on SQLite (test DB) and honoured on PostgreSQL."""
    if not raw_token:
        return None
    th = sl.hash_value(raw_token)
    stmt = select(SecurePaymentSession).where(SecurePaymentSession.token_hash == th)
    if lock:
        stmt = stmt.with_for_update()
    return (await db.execute(stmt)).scalar_one_or_none()


async def _expire_if_due(db: AsyncSession, session: SecurePaymentSession, now: datetime) -> bool:
    """Flip an ACTIVE session to EXPIRED when past its TTL. Returns True if it just expired."""
    if session.status == ACTIVE and now >= session.expires_at:
        session.status = EXPIRED
        await log_access(db, session, EV_EXPIRED, detail="TTL elapsed")
        await _sync_tx_status(db, session)
        await notify_admins(
            db, f"Secure link expired · Deposit {await _tx_ref(db, session)} · "
                f"Player {session.player_reference}", "⌛")
        return True
    return False


async def sweep_expired(db: AsyncSession, now: Optional[datetime] = None) -> int:
    """Expire every ACTIVE session past its TTL (lazy sweep run from the admin list / validate).
    Returns how many were expired. There is no general scheduler in this app, so expiry is
    reconciled on access rather than exactly at T+TTL — see the plan's limitations."""
    now = now or datetime.utcnow()
    due = (await db.execute(
        select(SecurePaymentSession).where(
            SecurePaymentSession.status == ACTIVE,
            SecurePaymentSession.expires_at <= now,
        )
    )).scalars().all()
    for s in due:
        await _expire_if_due(db, s, now)
    return len(due)


# ── Validate (safe read — NEVER consumes an opening) ────────────────────────────────────────────
async def validate(db: AsyncSession, raw_token: str, now: Optional[datetime] = None) -> dict:
    """Public, idempotent state read. Does not bind a device and does not count an opening, so a
    link preview or a refresh of the status page is harmless. Returns no bank details."""
    now = now or datetime.utcnow()
    session = await get_by_token(db, raw_token)
    if session is None:
        raise SecureLinkError(404, "not_found", "This payment link is invalid.")
    await _expire_if_due(db, session, now)
    return serialize_public(session)


# ── Activate (the single atomic opening gate) ────────────────────────────────────────────────────
@dataclass
class ActivateResult:
    session: SecurePaymentSession
    opening_number: int
    device_secret: Optional[str]   # set only when a NEW binding was issued (cookie must be set)
    csrf_token: str
    refreshed: bool


async def activate(
    db: AsyncSession, *, raw_token: str, device_cookie: Optional[str],
    ip: Optional[str], user_agent: Optional[str],
    now: Optional[datetime] = None, grace_seconds: int = 45,
) -> ActivateResult:
    """Open the payment page. MUST be called with the session row already locked
    (``with_for_update``) by the route so concurrent activations cannot bypass the cap.

    Opening-count rules:
      * first activation (no binding) → opening #1, issue device + CSRF secrets;
      * same device within `grace_seconds` of last access → a refresh, no increment;
      * same device, later → a new opening (blocked once the cap is reached);
      * different/absent device → rejected, no opening consumed, logged UNAUTHORIZED_ACCESS.
    """
    now = now or datetime.utcnow()
    session = await get_by_token(db, raw_token, lock=True)
    if session is None:
        raise SecureLinkError(404, "not_found", "This payment link is invalid.")

    await _expire_if_due(db, session, now)
    if session.status != ACTIVE:
        raise SecureLinkError(409, session.status.lower(), _terminal_message(session.status))

    # First activation — bind the device, start the opening count at 1.
    if not session.device_hash:
        device_secret = sl.new_device_secret()
        csrf = sl.new_csrf()
        session.device_hash = sl.hash_value(device_secret)
        session.csrf_secret = csrf
        session.opening_count = 1
        session.first_access_at = now
        session.last_access_at = now
        await log_access(db, session, EV_OPENED, opening_number=1, ip=ip, user_agent=user_agent)
        await log_access(db, session, EV_PAGE, opening_number=1, ip=ip, user_agent=user_agent)
        await notify_admins(db, await _open_message(db, session, 1), "🔓")
        return ActivateResult(session, 1, device_secret, csrf, refreshed=False)

    # Subsequent activation — the bound device must present the matching cookie.
    if not sl.constant_time_eq(sl.hash_value(device_cookie or ""), session.device_hash):
        await log_access(db, session, EV_UNAUTH, success=False, ip=ip, user_agent=user_agent,
                         detail="Device/session mismatch")
        await notify_admins(
            db, f"Suspicious access blocked · Deposit {await _tx_ref(db, session)} · "
                f"Player {session.player_reference} (different device)", "⚠️")
        raise SecureLinkError(
            403, "wrong_device",
            "This link was opened on another device and can only be continued there.")

    # Refresh within the grace window → do not consume an opening.
    if session.last_access_at and (now - session.last_access_at).total_seconds() <= grace_seconds:
        session.last_access_at = now
        return ActivateResult(session, session.opening_count, None, session.csrf_secret or "",
                              refreshed=True)

    # A genuine re-open. Enforce the cap atomically (route holds the row lock).
    if session.opening_count >= session.max_openings:
        await log_access(db, session, EV_UNAUTH, success=False, ip=ip, user_agent=user_agent,
                         detail=f"Opening limit ({session.max_openings}) reached")
        raise SecureLinkError(
            429, "max_openings",
            f"This link has reached its maximum of {session.max_openings} openings.")
    session.opening_count += 1
    session.last_access_at = now
    await log_access(db, session, EV_PAGE, opening_number=session.opening_count,
                     ip=ip, user_agent=user_agent)
    await notify_admins(db, await _open_message(db, session, session.opening_count), "🔓")
    return ActivateResult(session, session.opening_count, None, session.csrf_secret or "",
                          refreshed=False)


# ── Release bank details ─────────────────────────────────────────────────────────────────────────
async def release_details(
    db: AsyncSession, *, raw_token: str, device_cookie: Optional[str],
    ip: Optional[str] = None, user_agent: Optional[str] = None, now: Optional[datetime] = None,
) -> dict:
    """Return the receiving bank details to an ACTIVATED, device-matched player. This is the only
    place bank details reach a player. Does not increment the opening count (it is part of the
    opening already counted by `activate`)."""
    now = now or datetime.utcnow()
    session = await get_by_token(db, raw_token)
    if session is None:
        raise SecureLinkError(404, "not_found", "This payment link is invalid.")
    await _expire_if_due(db, session, now)
    if session.status != ACTIVE:
        raise SecureLinkError(409, session.status.lower(), _terminal_message(session.status))
    if not session.device_hash or not sl.constant_time_eq(
            sl.hash_value(device_cookie or ""), session.device_hash):
        await log_access(db, session, EV_UNAUTH, success=False, ip=ip, user_agent=user_agent,
                         detail="details requested without a valid device binding")
        raise SecureLinkError(403, "not_activated", "Open the payment page before viewing details.")
    await log_access(db, session, EV_BANK, opening_number=session.opening_count,
                     ip=ip, user_agent=user_agent)
    snap = json.loads(session.account_snapshot or "{}")
    return {
        "ref": await _tx_ref(db, session),
        "playerReference": session.player_reference,
        "amount": session.amount,
        "bankName": snap.get("bankName"),
        "accountName": snap.get("accountName"),
        "accountNumber": snap.get("accountNumber"),
        "ifsc": snap.get("ifsc"),
        "branch": snap.get("branch"),
        "accountType": snap.get("accountType"),
        "csrfToken": session.csrf_secret,
    }


# ── Submit proof ─────────────────────────────────────────────────────────────────────────────────
async def submit_proof(
    db: AsyncSession, *, raw_token: str, device_cookie: Optional[str], csrf_header: Optional[str],
    utr: str, proof_values: list[str],
    ip: Optional[str] = None, user_agent: Optional[str] = None, now: Optional[datetime] = None,
) -> dict:
    """Store the player's UTR + screenshot(s) on the SESSION (private), move the session to
    PROOF_SUBMITTED and the transaction to PENDING_APPROVAL, and alert Admins. After this, no
    further bank-detail access is possible."""
    now = now or datetime.utcnow()
    session = await get_by_token(db, raw_token)
    if session is None:
        raise SecureLinkError(404, "not_found", "This payment link is invalid.")
    await _expire_if_due(db, session, now)
    if session.status != ACTIVE:
        raise SecureLinkError(409, session.status.lower(), _terminal_message(session.status))
    if not session.device_hash or not sl.constant_time_eq(
            sl.hash_value(device_cookie or ""), session.device_hash):
        await log_access(db, session, EV_UNAUTH, success=False, ip=ip, user_agent=user_agent,
                         detail="proof submit without a valid device binding")
        raise SecureLinkError(403, "not_activated", "Open the payment page before submitting.")
    # CSRF double-submit: the header must match the secret issued at activation.
    if not sl.constant_time_eq(csrf_header, session.csrf_secret):
        raise SecureLinkError(403, "csrf", "Security check failed. Please reload and try again.")
    utr = (utr or "").strip()
    if not utr:
        raise SecureLinkError(400, "bad_request", "A UTR / reference number is required.")
    # Reuse the platform's validated, private-S3 proof pipeline (MIME/size/content validated;
    # uploaded to the private bucket when STORAGE_BACKEND=s3, else kept inline as today).
    stored = proofs_mod.clean_proofs(proof_values, None, field="secure_proofs")
    if not stored:
        raise SecureLinkError(400, "bad_request", "A payment screenshot is required.")

    session.submitted_utr = utr[:64]
    session.submitted_proofs = json.dumps([p for p in stored if p])
    session.proof_submitted_at = now
    session.status = PROOF_SUBMITTED
    await _sync_tx_status(db, session)   # → PENDING_APPROVAL
    await log_access(db, session, EV_PROOF, ip=ip, user_agent=user_agent, detail=f"UTR {utr[:64]}")
    await notify_admins(
        db, f"Secure deposit proof submitted · Deposit {await _tx_ref(db, session)} · "
            f"Player {session.player_reference} · UTR {utr[:64]}", "📎")
    return {"ok": True, "status": session.status}


# ── Admin actions ────────────────────────────────────────────────────────────────────────────────
async def revoke(db: AsyncSession, session: SecurePaymentSession, *, by: str, reason: Optional[str]) -> None:
    if session.status in TERMINAL and session.status != PROOF_SUBMITTED:
        # Already finished; revoking a completed/expired link is a no-op beyond recording intent.
        pass
    session.status = REVOKED
    session.revoked_at = datetime.utcnow()
    session.revoked_by = by
    session.revoke_reason = reason
    await _sync_tx_status(db, session)
    await log_access(db, session, EV_REVOKED, detail=(reason or "revoked by admin")[:255])


async def verify(
    db: AsyncSession, session: SecurePaymentSession, *, decision: str, remark: Optional[str], actor: User,
) -> None:
    """Approve (→ deposit DEPOSITED, session COMPLETED) or reject (→ deposit REJECTED, session
    REJECTED). A rejection remark is mandatory (checked here as well as in the route)."""
    decision = (decision or "").lower()
    tx = await _tx(db, session)
    if decision == "approve":
        session.status = COMPLETED
        session.verified_at = datetime.utcnow()
        session.verified_by = actor.name
        session.verify_remark = remark
        if tx is not None:
            tx.status = TxStatus.DEPOSITED
            tx.processed_by = actor.name
            tx.approved_by = tx.approved_by or actor.name
            tx.admin_action_at = datetime.utcnow()
    elif decision == "reject":
        if not (remark or "").strip():
            raise SecureLinkError(400, "bad_request", "A remark is required to reject.")
        session.status = REJECTED
        session.verified_at = datetime.utcnow()
        session.verified_by = actor.name
        session.verify_remark = remark
        if tx is not None:
            tx.status = TxStatus.REJECTED
            tx.reject_reason = remark
            tx.admin_action_at = datetime.utcnow()
    else:
        raise SecureLinkError(400, "bad_request", "Decision must be 'approve' or 'reject'.")


# ── Internal helpers ───────────────────────────────────────────────────────────────────────────
async def _tx(db: AsyncSession, session: SecurePaymentSession) -> Optional[Transaction]:
    return (await db.execute(
        select(Transaction).where(Transaction.id == session.transaction_id)
    )).scalar_one_or_none()


async def _tx_ref(db: AsyncSession, session: SecurePaymentSession) -> str:
    tx = await _tx(db, session)
    return tx.ref if tx else f"#{session.transaction_id}"


async def _sync_tx_status(db: AsyncSession, session: SecurePaymentSession) -> None:
    """Keep the owning transaction's status consistent with the session lifecycle."""
    tx = await _tx(db, session)
    if tx is None:
        return
    if session.status == PROOF_SUBMITTED and tx.status not in (TxStatus.DEPOSITED, TxStatus.REJECTED):
        tx.status = TxStatus.PENDING_APPROVAL
    elif session.status in (EXPIRED, REVOKED) and tx.status == TxStatus.ACCOUNT_REQUESTED:
        tx.status = TxStatus.CANCELLED


async def _open_message(db: AsyncSession, session: SecurePaymentSession, opening: int) -> str:
    return (f"Secure payment link opened · Deposit {await _tx_ref(db, session)} · "
            f"Player {session.player_reference} · ₹{session.amount:,.0f} · "
            f"Opening {opening}/{session.max_openings}")


def _terminal_message(status: str) -> str:
    return {
        EXPIRED: "This payment link has expired.",
        REVOKED: "This payment link has been revoked.",
        COMPLETED: "This deposit has already been completed.",
        REJECTED: "This deposit was rejected.",
        PROOF_SUBMITTED: "Payment proof has already been submitted for this link.",
    }.get(status, "This payment link is no longer available.")


# ── Serializers ──────────────────────────────────────────────────────────────────────────────────
def serialize_public(session: SecurePaymentSession) -> dict:
    """What the player page may know BEFORE activation — no bank details, no token."""
    return {
        "playerReference": session.player_reference,
        "amount": session.amount,
        "status": session.status,
        "expiresAt": _iso(session.expires_at),
        "openingCount": session.opening_count,
        "maxOpenings": session.max_openings,
        "alreadyBound": session.device_hash is not None,
        "proofSubmitted": session.proof_submitted_at is not None,
    }


def _link(session: SecurePaymentSession) -> Optional[str]:
    """The player URL, rebuilt by decrypting the recoverable token. None while PENDING_ACCOUNT (no
    token yet) AND when the sealed copy cannot be opened (missing/rotated key or tampered ciphertext)
    — in that case the merchant/Admin sees no link and an Admin must reissue; a token is NEVER
    silently regenerated here (the lookup hash and device binding would no longer match)."""
    if not session.link_token:
        return None
    raw = sl.decrypt_token(session.link_token)
    if not raw:
        return None
    base = (settings.SECURE_LINK_BASE_URL or "").rstrip("/")
    return f"{base}/pay/{raw}"


def serialize_merchant(session: SecurePaymentSession, tx: Optional[Transaction]) -> dict:
    """The merchant's redacted view: status, tracking and (once generated) the shareable link.
    NEVER bank details, proof or UTR."""
    return {
        "id": session.id,
        "ref": tx.ref if tx else None,
        "playerReference": session.player_reference,
        "amount": session.amount,
        "status": session.status,
        "link": _link(session),
        "createdAt": _iso(session.created_at),
        "expiresAt": _iso(session.expires_at),
        "openingCount": session.opening_count,
        "maxOpenings": session.max_openings,
        "firstAccessAt": _iso(session.first_access_at),
        "lastAccessAt": _iso(session.last_access_at),
        "proofSubmitted": session.proof_submitted_at is not None,
    }


def serialize_admin(session: SecurePaymentSession, tx: Optional[Transaction], *, with_details: bool) -> dict:
    """The Admin's full view. `with_details` adds the private bank snapshot + presigned proof URLs
    (admin-only); the list view omits them."""
    out = {
        "id": session.id,
        "ref": tx.ref if tx else None,
        "merchant": session.merchant_id,
        "merchantName": tx.merchant_name if tx else None,
        "playerReference": session.player_reference,
        "amount": session.amount,
        "status": session.status,
        "txStatus": getattr(tx.status, "value", None) if tx else None,
        "link": _link(session),
        "createdAt": _iso(session.created_at),
        "expiresAt": _iso(session.expires_at),
        "openingCount": session.opening_count,
        "maxOpenings": session.max_openings,
        "firstAccessAt": _iso(session.first_access_at),
        "lastAccessAt": _iso(session.last_access_at),
        "proofSubmitted": session.proof_submitted_at is not None,
        "proofSubmittedAt": _iso(session.proof_submitted_at),
        "utr": session.submitted_utr,
        "accountRef": session.account_ref,
        "revokedAt": _iso(session.revoked_at),
        "revokedBy": session.revoked_by,
        "revokeReason": session.revoke_reason,
        "verifiedAt": _iso(session.verified_at),
        "verifiedBy": session.verified_by,
        "verifyRemark": session.verify_remark,
        "deviceBound": session.device_hash is not None,
    }
    if with_details:
        out["bankDetails"] = json.loads(session.account_snapshot or "{}")
        # Presigned, admin-only URLs for the player's screenshots (private S3).
        refs = []
        try:
            refs = json.loads(session.submitted_proofs or "[]")
        except (ValueError, TypeError):
            refs = []
        out["proofs"] = [u for u in (storage.resolve_value(r) for r in refs) if u]
    return out


def serialize_activity(row: SecurePaymentAccess) -> dict:
    ua = presence.parse_user_agent(row.user_agent) if row.user_agent else {}
    return {
        "id": row.id,
        "eventType": row.event_type,
        "label": _EVENT_LABEL.get(row.event_type, row.event_type),
        "openingNumber": row.opening_number,
        "success": row.success,
        "ip": row.ip_address,
        "device": ua,
        "detail": row.detail,
        "at": _iso(row.created_at),
    }


def _iso(dt: Optional[datetime]) -> Optional[str]:
    return (dt.isoformat() + "Z") if dt else None
