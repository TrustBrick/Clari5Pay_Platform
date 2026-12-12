"""Secure Payment Link state machine — the one place that decides what a player may do.

A secure link is NOT a deposit type. It is the way the receiving bank details of an ordinary
Bank/UPI deposit are distributed: when a receiving account is assigned to such a deposit (by the
Admin on the normal deposit screen, or by automatic allocation) a link is generated against that
same deposit. The merchant shares it; the PLAYER opens it, is shown the receiving account on a
hosted page (device-bound, capped openings, TTL validity) and submits a UTR + screenshot. The
Admin approves or rejects the deposit on the normal deposit screen. Every rule here is enforced
server-side; the hosted page is only a view.

Design points worth stating:

* **Security history lives on the transaction.** ``Transaction.secure_delivery_at`` is set the
  first time a deposit's account is delivered this way (or the delivery fails) and is never
  cleared. Merchant redaction keys off it, so it survives expiry, revocation, cancellation,
  rejection and reissue.
* **Player evidence lives on the session.** The UTR and screenshots are never written to any
  ``transactions`` column that a merchant, Supervisor or Manager serializer reads.
* **An opening is a payment-page ACTIVATION on the bound device, not an HTTP GET.** ``validate``
  never counts. Counting happens only in ``activate``, under row locks, with a refresh grace.
* **Lock order is always transaction row, then session row**, so assignment, activation, proof
  submission, approval, revocation and cancellation of one deposit serialize without deadlock.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Optional

from fastapi import HTTPException
from starlette.concurrency import run_in_threadpool
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import merchant_device as mdev
from app.core import proofs as proofs_mod
from app.core import secure_links as sl
from app.core import storage
from app.core.uploads import validate_proof_content
from app.core.config import settings
from app.core.revocation import is_jti_revoked
from app.core.security import decode_token, token_jti, token_version_matches
from app.models.models import (
    AccountMaster, AdminUpi, Notification, SecurePaymentAccess, SecurePaymentSession, Transaction,
    TxStatus, User, UserRole,
)
from app.services import presence, tg_notify as tgn

# ── Which deposits use secure delivery ───────────────────────────────────────────────────────
# A positive allowlist: a deposit type that is not named here (CDM, every Card type, Cash, Crypto,
# anything added later) keeps its existing flow untouched. BANK is retired for new requests but
# existing rows carrying it are bank transfers and are delivered the same way.
ELIGIBLE_DEPOSIT_TYPES = ("UPI", "IMPS", "NEFT", "RTGS", "BANK")
# The deposit type an earlier unreleased build created. Never created any more; rows that exist are
# treated as secure so they stay redacted.
LEGACY_DEPOSIT_TYPE = "SECURE_LINK"

# Transaction states in which an account may be assigned (or re-assigned) to a secure deposit.
ASSIGNABLE_TX = (TxStatus.ACCOUNT_REQUESTED, TxStatus.NO_ELIGIBLE_ACCOUNT, TxStatus.ACCOUNT_SUBMITTED)

# ── Session status vocabulary ────────────────────────────────────────────────────────────────
ACTIVE = "ACTIVE"
PROOF_SUBMITTED = "PROOF_SUBMITTED"
EXPIRED = "EXPIRED"
REVOKED = "REVOKED"
COMPLETED = "COMPLETED"
REJECTED = "REJECTED"
# A session in one of these holds (or has decided on) the player's payment: never superseded.
SETTLED = (PROOF_SUBMITTED, COMPLETED, REJECTED)
# Reported for a secure deposit whose delivery failed and therefore has no session at all.
NO_LINK = "NO_LINK"

# Access-log event types.
EV_ACCOUNT = "ACCOUNT_SELECTED"
EV_GENERATED = "LINK_GENERATED"
EV_OPENED = "LINK_OPENED"
EV_PAGE = "PAGE_ACCESSED"
EV_BANK = "BANK_DETAILS_DISPLAYED"
EV_PROOF = "PROOF_SUBMITTED"
EV_EXPIRED = "LINK_EXPIRED"
EV_REVOKED = "LINK_REVOKED"
EV_REPLACED = "LINK_REPLACED"
EV_APPROVED = "PROOF_APPROVED"
EV_REJECTED = "PROOF_REJECTED"
EV_UNAUTH = "UNAUTHORIZED_ACCESS"
EV_MERCHANT_BLOCKED = "MERCHANT_DEVICE_BLOCKED"

_EVENT_LABEL = {
    EV_ACCOUNT: "Receiving account assigned",
    EV_GENERATED: "Secure link generated",
    EV_OPENED: "Link opened",
    EV_PAGE: "Payment page accessed",
    EV_BANK: "Bank details displayed",
    EV_PROOF: "Payment proof submitted",
    EV_EXPIRED: "Link expired",
    EV_REVOKED: "Link revoked",
    EV_REPLACED: "Link replaced",
    EV_APPROVED: "Payment proof approved",
    EV_REJECTED: "Payment proof rejected",
    EV_UNAUTH: "Unauthorized access attempt",
    EV_MERCHANT_BLOCKED: "Merchant/admin device blocked",
}

# A UTR / bank reference: 6–64 letters, digits, "/" or "-". Never silently truncated.
_UTR_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9/-]{5,63}$")


def is_secure(tx: Transaction) -> bool:
    """Whether this deposit's receiving details were ever distributed (or meant to be distributed)
    by secure link. Permanent: drives merchant redaction whatever state the link is in now."""
    return (tx.secure_delivery_at is not None
            or (tx.deposit_type or "").upper() == LEGACY_DEPOSIT_TYPE)


def is_eligible(tx: Transaction) -> bool:
    """Whether assigning a receiving account to this deposit must deliver it by secure link."""
    return bool(
        settings.secure_links_enabled
        and tx.type is not None and tx.type.value.startswith("DEPOSIT")
        and (tx.deposit_type or "").upper() in ELIGIBLE_DEPOSIT_TYPES
    )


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


# ── Merchant Device Exclusion ────────────────────────────────────────────────────────────────────
# A browser that has ever authenticated as a Merchant/Admin/Super Admin must never reach the
# player-side bank details, UTR or proof on that same device — see app/core/merchant_device.py.
# This check runs FIRST in every player-facing function below, before any lookup that could reveal
# whether the token is real, and before any mutation (opening count, device binding).
async def _merchant_or_admin_bearer(db: AsyncSession, auth_header: Optional[str]) -> bool:
    """True iff `auth_header` is a currently-valid "Bearer <jwt>" for an active Merchant/Admin/
    Super Admin. A merchant who is still logged in on this device is blocked even if their cookie
    marker was somehow lost (e.g. a cleared cookie jar that kept localStorage), because the bearer
    token itself proves who is asking. Mirrors every check app.core.deps.get_current_user performs
    (active, token_version, per-session jti revocation) so a token /logout already revoked here is
    never treated as "live"."""
    if not auth_header or not auth_header.lower().startswith("bearer "):
        return False
    raw = auth_header[7:].strip()
    payload = decode_token(raw)
    if not payload or payload.get("sub") is None:
        return False
    user = (await db.execute(
        select(User).where(User.id == int(payload["sub"]))
    )).scalar_one_or_none()
    if user is None or not user.active or not token_version_matches(payload, user):
        return False
    if await is_jti_revoked(db, token_jti(payload)):
        return False
    return user.role in (UserRole.MERCHANT, UserRole.ADMIN, UserRole.SUPER_ADMIN)


async def _merchant_device_blocked(
    db: AsyncSession, *, merchant_marker: Optional[str], auth_header: Optional[str],
) -> bool:
    """Whether THIS request must be refused as a merchant/admin device. Fails CLOSED: any error
    while classifying the device is treated as blocked, never as allowed — the inverse of every
    other helper in this module, which fails safe toward the player."""
    try:
        if await _merchant_or_admin_bearer(db, auth_header):
            return True
        return await mdev.is_registered(db, merchant_marker)
    except Exception:
        return True


async def _find_session_by_token(db: AsyncSession, raw_token: Optional[str]) -> Optional[SecurePaymentSession]:
    """Unlocked lookup used only to log a refusal — never for anything that changes state. Kept
    separate from `_lock_by_token` so a storm of blocked requests cannot pile up row locks."""
    if not raw_token or not isinstance(raw_token, str):
        return None
    return (await db.execute(
        select(SecurePaymentSession).where(SecurePaymentSession.token_hash == sl.hash_value(raw_token))
    )).scalar_one_or_none()


async def _enforce_device_exclusion(
    db: AsyncSession, *, raw_token: Optional[str], merchant_marker: Optional[str],
    auth_header: Optional[str], ip: Optional[str] = None, user_agent: Optional[str] = None,
) -> None:
    """Raise the SAME "invalid link" error a nonexistent token gets, so a blocked merchant/admin
    device can never distinguish a real-but-blocked link from a made-up one. Does not touch the
    player's opening count or device binding either way."""
    if not await _merchant_device_blocked(db, merchant_marker=merchant_marker, auth_header=auth_header):
        return
    session = await _find_session_by_token(db, raw_token)
    if session is not None:
        await log_access(db, session, EV_MERCHANT_BLOCKED, success=False, ip=ip, user_agent=user_agent,
                         detail="merchant/admin device")
        await notify_admins(
            db, f"Merchant/admin device blocked · Deposit {await _tx_ref(db, session)} · "
                f"Player {session.player_reference}", "⚠️")
    raise SecureLinkError(404, "not_found", "This payment link is invalid.")


# ── Admin notification fan-out ──────────────────────────────────────────────────────────────────
async def notify_admins(db: AsyncSession, message: str, icon: str = "🔗") -> None:
    """Persist a notification to EVERY active Admin and Super Admin. The header bell polls, so the
    alert appears without a page refresh, and because it is persisted a reconnecting Admin still
    sees events they missed while away."""
    rows = (await db.execute(
        select(User.id).where(
            User.role.in_([UserRole.ADMIN, UserRole.SUPER_ADMIN]),
            User.active == True,  # noqa: E712
        )
    )).scalars().all()
    for uid in rows:
        db.add(Notification(user_id=uid, message=message, icon=icon))


# ── Locks ─────────────────────────────────────────────────────────────────────────────────────
async def lock_tx(db: AsyncSession, tx: Transaction) -> Transaction:
    """Take the deposit row ``FOR UPDATE`` and refresh the instance from the committed row. Call
    BEFORE changing anything on ``tx`` (the refresh overwrites unflushed changes). The lock is a
    no-op on SQLite and honoured on PostgreSQL."""
    return (await db.execute(
        select(Transaction).where(Transaction.id == tx.id)
        .with_for_update().execution_options(populate_existing=True)
    )).scalar_one()


async def newest_session(
    db: AsyncSession, tx_id: int, *, lock: bool = False,
) -> Optional[SecurePaymentSession]:
    stmt = (select(SecurePaymentSession)
            .where(SecurePaymentSession.transaction_id == tx_id)
            .order_by(SecurePaymentSession.id.desc()).limit(1))
    if lock:
        stmt = stmt.with_for_update().execution_options(populate_existing=True)
    return (await db.execute(stmt)).scalar_one_or_none()


# ── Delivery: prepare (no writes) then deliver (writes), both inside the assignment ───────────
@dataclass
class LinkMaterial:
    """Everything needed to issue a link, built and validated BEFORE the deposit is changed, so a
    link that cannot be generated leaves no assignment behind."""
    account_ref: str
    snapshot: dict
    raw_token: str
    sealed_token: str


def _clean(value) -> Optional[str]:
    return (str(value).strip() or None) if value is not None else None


async def prepare(
    db: AsyncSession, tx: Transaction, account_ref: str, upi_id: Optional[str],
) -> LinkMaterial:
    """Validate that a usable, sealed link can be generated for ``account_ref``. Writes nothing."""
    if not sl.encryption_available():
        raise SecureLinkError(
            409, "no_encryption",
            "A secure payment link cannot be generated: link encryption is not configured.")
    if not tx.amount or tx.amount <= 0:
        raise SecureLinkError(409, "bad_amount", "A secure payment link needs a positive amount.")
    ref = (account_ref or "").strip()
    account = (await db.execute(
        select(AccountMaster).where(AccountMaster.reference_number == ref)
    )).scalar_one_or_none() if ref else None
    if account is None:
        raise SecureLinkError(
            409, "no_account",
            "A secure payment link can only be generated for a managed receiving account.")
    upi = _clean(upi_id)
    if not upi and (tx.deposit_type or "").upper() == "UPI":
        upi = (await db.execute(
            select(AdminUpi.upi_id)
            .where(AdminUpi.account_ref == ref, AdminUpi.status == "ACTIVE")
            .order_by(AdminUpi.id.asc()).limit(1)
        )).scalar_one_or_none()
    snapshot = {
        "bankName": _clean(account.bank_name),
        "accountName": _clean(account.account_name),
        "accountNumber": _clean(account.account_number),
        "ifsc": _clean(account.ifsc_code),
        "branch": _clean(account.branch),
        "accountType": getattr(account.account_type, "value", str(account.account_type)),
        "accountRef": account.reference_number,
        "upiId": _clean(upi),
    }
    # The link must carry something the player can actually pay to, for THIS deposit's method. A UPI
    # deposit without a usable UPI ID would otherwise reach the player as an empty page (the bank
    # fields are never substituted), so no link is generated and the Admin is told why.
    if (tx.deposit_type or "").upper() in UPI_METHODS:
        if not _valid_upi(snapshot["upiId"]):
            raise SecureLinkError(
                409, "no_upi_id",
                "A UPI payment link cannot be generated: the selected receiving account has no "
                "active UPI ID. Add one in UPI Management, or choose another account.")
    elif not (snapshot["accountNumber"] and snapshot["ifsc"]):
        raise SecureLinkError(
            409, "account_incomplete",
            "The selected account has no account number with IFSC for a bank-transfer deposit.")
    raw = sl.new_token()
    sealed = sl.encrypt_token(raw)
    if sealed == raw or sl.decrypt_token(sealed) != raw:
        raise SecureLinkError(409, "no_encryption",
                              "A secure payment link could not be sealed. Check the encryption key.")
    return LinkMaterial(ref, snapshot, raw, sealed)


async def live_session_for(
    db: AsyncSession, tx: Transaction, account_ref: str, upi_id: Optional[str],
) -> Optional[SecurePaymentSession]:
    """The deposit's usable link for exactly this account (and UPI ID, when one was chosen), if it
    has one. A retried assignment that finds it changes nothing."""
    s = await newest_session(db, tx.id, lock=True)
    if s is None or effective_status(s) != ACTIVE or s.account_ref != (account_ref or "").strip():
        return None
    if upi_id and json.loads(s.account_snapshot or "{}").get("upiId") != upi_id.strip():
        return None
    return s


async def assert_assignable(db: AsyncSession, tx: Transaction) -> None:
    """Refuse to (re)assign an account to a secure deposit that has moved on. ``tx`` must be locked."""
    if not settings.secure_links_enabled:
        raise SecureLinkError(
            409, "disabled",
            "This deposit uses secure payment links, which are currently switched off.")
    if (tx.deposit_type or "").upper() == LEGACY_DEPOSIT_TYPE:
        raise SecureLinkError(409, "legacy", "This legacy secure request can no longer be assigned.")
    if tx.cancelled_at is not None:
        raise SecureLinkError(409, "cancelled", "The merchant cancelled this deposit.")
    if tx.status not in ASSIGNABLE_TX:
        raise SecureLinkError(
            409, "not_assignable",
            "An account can no longer be assigned: payment proof is submitted or the deposit is finalised.")
    s = await newest_session(db, tx.id, lock=True)
    if s is not None and s.status in SETTLED:
        raise SecureLinkError(409, "not_assignable",
                              "The player has already submitted payment proof for this deposit.")


async def deliver(
    db: AsyncSession, tx: Transaction, material: LinkMaterial, *, actor_name: str,
) -> SecurePaymentSession:
    """Issue the link for an assignment. ``tx`` must be locked and :func:`assert_assignable` have
    passed. Any earlier link of the deposit is invalidated first, so at most one is ever usable."""
    previous = await newest_session(db, tx.id, lock=True)
    if previous is not None:
        await expire_if_due(db, previous, datetime.utcnow())
        if previous.status == ACTIVE:
            _mark_revoked(previous, by=actor_name, reason="replaced by a new link")
            await log_access(db, previous, EV_REVOKED, detail="replaced by a new link")
        await log_access(db, previous, EV_REPLACED, detail=f"reissued by {actor_name}")
        # The old row must leave ACTIVE before the new one is inserted (one live link per deposit
        # is also a unique index), and the application session does not autoflush.
        await db.flush()
    now = datetime.utcnow()
    session = SecurePaymentSession(
        transaction_id=tx.id,
        merchant_id=tx.merchant_id,
        player_reference=(tx.member_id or tx.member_name or tx.ref)[:128],
        amount=tx.amount,
        account_ref=material.account_ref,
        account_snapshot=json.dumps(material.snapshot),
        token_hash=sl.hash_value(material.raw_token),
        link_token=material.sealed_token,
        status=ACTIVE,
        opening_count=0,
        max_openings=settings.SECURE_LINK_MAX_OPENINGS,
        created_at=now,
        expires_at=now + timedelta(minutes=settings.SECURE_LINK_TTL_MINUTES),
    )
    db.add(session)
    tx.secure_delivery_at = tx.secure_delivery_at or now
    await db.flush()
    await log_access(db, session, EV_ACCOUNT,
                     detail=f"{material.account_ref} · {material.snapshot.get('bankName')} · {actor_name}")
    await log_access(db, session, EV_GENERATED, detail=f"Link generated for {tx.ref}")
    return session


# ── Lookup + expiry sweep ───────────────────────────────────────────────────────────────────────
async def _lock_by_token(
    db: AsyncSession, raw_token: str,
) -> tuple[SecurePaymentSession, Transaction]:
    """The session a raw token names and its deposit, both locked (deposit first). Anything unknown
    raises the same "invalid link" error."""
    invalid = SecureLinkError(404, "not_found", "This payment link is invalid.")
    if not raw_token or not isinstance(raw_token, str):
        raise invalid
    found = (await db.execute(
        select(SecurePaymentSession.id, SecurePaymentSession.transaction_id)
        .where(SecurePaymentSession.token_hash == sl.hash_value(raw_token))
    )).first()
    if found is None:
        raise invalid
    tx = (await db.execute(
        select(Transaction).where(Transaction.id == found.transaction_id)
        .with_for_update().execution_options(populate_existing=True)
    )).scalar_one_or_none()
    session = (await db.execute(
        select(SecurePaymentSession).where(SecurePaymentSession.id == found.id)
        .with_for_update().execution_options(populate_existing=True)
    )).scalar_one_or_none()
    if tx is None or session is None:
        raise invalid
    return session, tx


def _require_payable(tx: Transaction) -> None:
    """The deposit itself must still be awaiting the player's payment."""
    if tx.status != TxStatus.ACCOUNT_SUBMITTED or tx.cancelled_at is not None:
        raise SecureLinkError(409, "not_payable", "This payment link is no longer available.")


async def expire_if_due(db: AsyncSession, session: SecurePaymentSession, now: datetime) -> bool:
    """Flip an ACTIVE session to EXPIRED when past its TTL. Returns True if it just expired. The
    deposit keeps its state: the Admin reissues a link or rejects it on the normal screen."""
    if session.status == ACTIVE and session.expires_at is not None and now >= session.expires_at:
        session.status = EXPIRED
        await log_access(db, session, EV_EXPIRED, detail="TTL elapsed")
        await notify_admins(
            db, f"Secure link expired · Deposit {await _tx_ref(db, session)} · "
                f"Player {session.player_reference}", "⌛")
        return True
    return False


async def sweep_expired(db: AsyncSession, now: Optional[datetime] = None) -> int:
    """Expire every ACTIVE session past its TTL (lazy sweep run from the Admin monitor). Returns how
    many were expired. There is no general scheduler in this app, so expiry is written on access;
    every read path computes it independently through :func:`effective_status`."""
    now = now or datetime.utcnow()
    stmt = select(SecurePaymentSession).where(
        SecurePaymentSession.status == ACTIVE,
        SecurePaymentSession.expires_at <= now,
    )
    # Rows another request is working on are left to it.
    due = (await db.execute(stmt.with_for_update(skip_locked=True))).scalars().all()
    for s in due:
        await expire_if_due(db, s, now)
    if due:
        await db.flush()
    return len(due)


# ── Lookups shared by the routes ────────────────────────────────────────────────────────────────
def effective_status(session: SecurePaymentSession, now: Optional[datetime] = None) -> str:
    """The status as of now: an ACTIVE link past its TTL reads EXPIRED even before a sweep has
    written it. Read-only."""
    now = now or datetime.utcnow()
    if session.status == ACTIVE and session.expires_at is not None and now >= session.expires_at:
        return EXPIRED
    return session.status


async def newest_sessions(
    db: AsyncSession, transaction_ids: list[int],
) -> dict[int, SecurePaymentSession]:
    """transaction id → its newest session. Only the newest session of a deposit is ever usable."""
    if not transaction_ids:
        return {}
    rows = (await db.execute(
        select(SecurePaymentSession)
        .where(SecurePaymentSession.transaction_id.in_(transaction_ids))
        .order_by(SecurePaymentSession.id.asc())
    )).scalars().all()
    return {r.transaction_id: r for r in rows}


async def is_newest(db: AsyncSession, session: SecurePaymentSession) -> bool:
    newer = (await db.execute(
        select(SecurePaymentSession.id).where(
            SecurePaymentSession.transaction_id == session.transaction_id,
            SecurePaymentSession.id > session.id,
        ).limit(1)
    )).scalar_one_or_none()
    return newer is None


async def transaction_views(db: AsyncSession, refs: list[str], viewer: User) -> dict[str, dict]:
    """ref → the secure-delivery fields to merge into that deposit's payload for ``viewer``. Only
    secure deposits appear. Never contains bank details, UTR or proof; the link is given only to the
    Admin and to the user who raised the deposit, and only while it is usable."""
    if not refs:
        return {}
    txs = (await db.execute(
        select(Transaction.id, Transaction.ref, Transaction.status, Transaction.cancelled_at,
               Transaction.merchant_id)
        .where(Transaction.ref.in_(refs),
               (Transaction.secure_delivery_at.is_not(None))
               | (Transaction.deposit_type == LEGACY_DEPOSIT_TYPE))
    )).all()
    newest = await newest_sessions(db, [t.id for t in txs])
    admin = viewer.role in (UserRole.ADMIN, UserRole.SUPER_ADMIN)
    out = {}
    for t in txs:
        s = newest.get(t.id)
        status = effective_status(s) if s else NO_LINK
        usable = (s is not None and status == ACTIVE and settings.secure_links_enabled
                  and t.status == TxStatus.ACCOUNT_SUBMITTED and t.cancelled_at is None)
        out[t.ref] = {
            "secureDelivery": True,
            "secureStatus": status,
            "secureLink": link_url(s) if usable and (admin or viewer.id == t.merchant_id) else None,
            "secureExpiresAt": _iso(s.expires_at) if s else None,
        }
    return out


# ── Validate (safe read — NEVER consumes an opening) ────────────────────────────────────────────
async def validate(
    db: AsyncSession, raw_token: str, now: Optional[datetime] = None, *,
    merchant_marker: Optional[str] = None, auth_header: Optional[str] = None,
) -> dict:
    """Public, idempotent state read. Does not bind a device and does not count an opening, so a
    link preview or a refresh of the status page is harmless. Returns no bank details."""
    await _enforce_device_exclusion(db, raw_token=raw_token, merchant_marker=merchant_marker,
                                    auth_header=auth_header)
    now = now or datetime.utcnow()
    # Locked: this read may write the expiry, which must not overwrite a concurrent submission.
    session, _ = await _lock_by_token(db, raw_token)
    await expire_if_due(db, session, now)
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
    merchant_marker: Optional[str] = None, auth_header: Optional[str] = None,
) -> ActivateResult:
    """Open the payment page. The deposit and session rows are locked here, so concurrent
    activations serialize and cannot bypass the cap.

    Opening-count rules:
      * first activation (no binding) → opening #1, issue device + CSRF secrets;
      * same device within `grace_seconds` of last access → a refresh, no increment;
      * same device, later → a new opening (blocked once the cap is reached);
      * different/absent device → rejected, no opening consumed, logged UNAUTHORIZED_ACCESS.

    A merchant/admin device never reaches any of the above — it is refused first, before the
    opening count or device binding changes at all.
    """
    await _enforce_device_exclusion(db, raw_token=raw_token, merchant_marker=merchant_marker,
                                    auth_header=auth_header, ip=ip, user_agent=user_agent)
    now = now or datetime.utcnow()
    session, tx = await _lock_by_token(db, raw_token)

    await expire_if_due(db, session, now)
    if session.status != ACTIVE:
        raise SecureLinkError(409, session.status.lower(), _terminal_message(session.status))
    _require_payable(tx)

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
        # First and final openings are notified; middle openings only land in the access log, to
        # keep the Admin bell useful at scale. Max=1 collapses to a single notification.
        await notify_admins(db, await _open_message(db, session, 1), "🔓")
        return ActivateResult(session, 1, device_secret, csrf, refreshed=False)

    # Subsequent activation — the bound device must present the matching cookie.
    if not sl.constant_time_eq(sl.hash_value(device_cookie or ""), session.device_hash):
        await _record_attempt(db, session, "Device/session mismatch", ip=ip, user_agent=user_agent)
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
        await _record_attempt(db, session, f"Opening limit ({session.max_openings}) reached",
                              ip=ip, user_agent=user_agent)
        raise SecureLinkError(
            429, "max_openings",
            f"This link has reached its maximum of {session.max_openings} openings.")
    session.opening_count += 1
    session.last_access_at = now
    await log_access(db, session, EV_PAGE, opening_number=session.opening_count,
                     ip=ip, user_agent=user_agent)
    # Only the final opening (equal to the cap) is notified; every opening is still in the access
    # log. The first opening is covered by the new-binding branch above.
    if session.opening_count >= session.max_openings:
        await notify_admins(db, await _open_message(db, session, session.opening_count), "🔓")
    return ActivateResult(session, session.opening_count, None, session.csrf_secret or "",
                          refreshed=False)


# ── Release bank details ─────────────────────────────────────────────────────────────────────────
# ── What a player may be shown, decided ONLY by the deposit's own payment method ─────────────────
UPI_METHODS = ("UPI",)
BANK_METHODS = ("IMPS", "NEFT", "RTGS", "BANK")


_UPI_RE = re.compile(r"^[A-Za-z0-9._-]{2,256}@[A-Za-z][A-Za-z0-9.-]{1,63}$")


def _valid_upi(value: Optional[str]) -> bool:
    """A usable UPI ID looks like ``handle@psp`` — not blank, no spaces."""
    return bool(value and _UPI_RE.match(value.strip()))


def player_details(tx: Transaction, session: SecurePaymentSession) -> dict:
    """The player-facing payment instructions, whitelisted per payment method.

    The method comes from the ORIGINAL deposit row (``tx.deposit_type``) — never from the request,
    the token or anything the player's browser can alter. The fields are assembled here, on the
    server, so a field that does not belong to the method is not merely hidden: it is never in the
    response at all.

    * UPI                      → UPI ID (+ payee name). No bank name / account number / IFSC / branch.
    * IMPS / NEFT / RTGS / BANK → account name, bank, account number, IFSC, branch. No UPI ID.
    * anything else            → reference, amount and method only; nothing to pay to is released.

    The internal account reference, account type and any merchant-side data are never included.
    """
    snap = json.loads(session.account_snapshot or "{}")
    method = (tx.deposit_type or "").upper()
    out = {
        "ref": tx.ref,
        "playerReference": session.player_reference,
        "amount": session.amount,
        "paymentMethod": tx.deposit_type,
        "expiresAt": _iso(session.expires_at),
        "csrfToken": session.csrf_secret,
    }
    if method in UPI_METHODS:
        out["upiId"] = snap.get("upiId")
        out["accountName"] = snap.get("accountName")
    elif method in BANK_METHODS:
        out.update(
            accountName=snap.get("accountName"), bankName=snap.get("bankName"),
            accountNumber=snap.get("accountNumber"), ifsc=snap.get("ifsc"),
            branch=snap.get("branch"),
        )
    return out

async def release_details(
    db: AsyncSession, *, raw_token: str, device_cookie: Optional[str],
    ip: Optional[str] = None, user_agent: Optional[str] = None, now: Optional[datetime] = None,
    merchant_marker: Optional[str] = None, auth_header: Optional[str] = None,
) -> dict:
    """Return the receiving bank details to an ACTIVATED, device-matched player. This is the only
    place bank details reach a player. Does not increment the opening count (it is part of the
    opening already counted by `activate`)."""
    await _enforce_device_exclusion(db, raw_token=raw_token, merchant_marker=merchant_marker,
                                    auth_header=auth_header, ip=ip, user_agent=user_agent)
    now = now or datetime.utcnow()
    # Locked: this read may write the expiry, which must not overwrite a concurrent submission.
    session, tx = await _lock_by_token(db, raw_token)
    await expire_if_due(db, session, now)
    if session.status != ACTIVE:
        raise SecureLinkError(409, session.status.lower(), _terminal_message(session.status))
    _require_payable(tx)
    if not session.device_hash or not sl.constant_time_eq(
            sl.hash_value(device_cookie or ""), session.device_hash):
        await _record_attempt(db, session, "details requested without a valid device binding",
                              ip=ip, user_agent=user_agent)
        raise SecureLinkError(403, "not_activated", "Open the payment page before viewing details.")
    await log_access(db, session, EV_BANK, opening_number=session.opening_count,
                     ip=ip, user_agent=user_agent)
    return player_details(tx, session)


# ── Submit proof ─────────────────────────────────────────────────────────────────────────────────
async def submit_proof(
    db: AsyncSession, *, raw_token: str, device_cookie: Optional[str], csrf_header: Optional[str],
    utr: str, proof_values: list[str],
    ip: Optional[str] = None, user_agent: Optional[str] = None, now: Optional[datetime] = None,
    merchant_marker: Optional[str] = None, auth_header: Optional[str] = None,
) -> dict:
    """Store the player's UTR + screenshot(s) on the SESSION (private), move the session to
    PROOF_SUBMITTED and the deposit to SLIP_SUBMITTED — the Admin's normal final-approval state, with
    no Supervisor/Manager hop — and alert Admins. After this, no further bank-detail access is
    possible."""
    await _enforce_device_exclusion(db, raw_token=raw_token, merchant_marker=merchant_marker,
                                    auth_header=auth_header, ip=ip, user_agent=user_agent)
    now = now or datetime.utcnow()
    # Locked, so a concurrent revoke / cancel / second submission cannot be overwritten.
    session, tx = await _lock_by_token(db, raw_token)
    await expire_if_due(db, session, now)
    if session.status != ACTIVE:
        raise SecureLinkError(409, session.status.lower(), _terminal_message(session.status))
    if not session.device_hash or not sl.constant_time_eq(
            sl.hash_value(device_cookie or ""), session.device_hash):
        await _record_attempt(db, session, "proof submit without a valid device binding",
                              ip=ip, user_agent=user_agent)
        raise SecureLinkError(403, "not_activated", "Open the payment page before submitting.")
    # CSRF double-submit: the header must match the secret issued at activation.
    if not sl.constant_time_eq(csrf_header, session.csrf_secret):
        await _record_attempt(db, session, "proof submit with a missing or wrong CSRF token",
                              ip=ip, user_agent=user_agent)
        raise SecureLinkError(403, "csrf", "Security check failed. Please reload and try again.")
    _require_payable(tx)
    utr = (utr or "").strip()
    if not _UTR_RE.match(utr):
        raise SecureLinkError(
            400, "bad_request",
            "Enter the UTR / reference number from your payment (6 to 64 letters or digits).")
    # Reuse the platform's validated, private-S3 proof pipeline (MIME/size/content validated;
    # uploaded to the private bucket when STORAGE_BACKEND=s3, else kept inline as today).
    if not [p for p in proof_values if p]:
        raise SecureLinkError(400, "bad_request", "A payment screenshot is required.")
    # CONTENT check BEFORE anything is stored or any status changes: every file must decode with a
    # trusted image decoder as the format it claims (or be a well-formed PDF). A fake, corrupted,
    # truncated or unsupported file is refused here, so it never reaches storage or the Admin and
    # the deposit stays awaiting payment. Decoding is CPU-bound, so it runs off the event loop.
    for p in proof_values:
        if not p:
            continue
        try:
            await run_in_threadpool(validate_proof_content, p)
        except HTTPException as exc:
            raise SecureLinkError(400, "bad_proof", str(exc.detail))
    stored = proofs_mod.clean_proofs(proof_values, None, field="secure_proofs")
    if not stored:
        raise SecureLinkError(400, "bad_request", "A payment screenshot is required.")

    session.submitted_utr = utr
    session.submitted_proofs = json.dumps([p for p in stored if p])
    session.proof_submitted_at = now
    session.status = PROOF_SUBMITTED
    tx.status = TxStatus.SLIP_SUBMITTED
    await log_access(db, session, EV_PROOF, ip=ip, user_agent=user_agent, detail=f"UTR {utr}")
    await notify_admins(db, f"{tx.ref}: player payment proof submitted — review and approve", "📎")
    await tgn.notify(db, tx, "ADMIN", "secure_proof")
    # Status only: the merchant never receives the UTR or the screenshot.
    db.add(Notification(user_id=tx.merchant_id,
                        message=f"{tx.ref}: payment submitted — awaiting verification", icon="📎"))
    return {"ok": True, "status": session.status}


# ── Actions from the normal deposit workflow (``tx`` locked by the caller) ───────────────────
async def revoke(
    db: AsyncSession, tx: Transaction, *, by: str, reason: Optional[str],
) -> SecurePaymentSession:
    """Admin revokes the deposit's usable link. A finished, expired or already-revoked link — and one
    whose proof awaits verification — is refused, so a revoke can never rewrite an outcome."""
    s = await newest_session(db, tx.id, lock=True)
    if s is None:
        raise SecureLinkError(409, "not_revocable", "This deposit has no secure link to revoke.")
    if effective_status(s) != ACTIVE:
        status = effective_status(s)
        message = ("Payment proof has been submitted. Approve or reject the deposit instead."
                   if status == PROOF_SUBMITTED
                   else f"This link is already {status.lower()} and cannot be revoked.")
        raise SecureLinkError(409, "not_revocable", message)
    _mark_revoked(s, by=by, reason=reason or "revoked by admin")
    await log_access(db, s, EV_REVOKED, detail=(reason or "revoked by admin")[:255])
    return s


async def approve(db: AsyncSession, tx: Transaction, *, actor: User) -> SecurePaymentSession:
    """The check behind Mark Deposited on a secure deposit: only submitted proof can be approved.
    Legacy ``SECURE_LINK`` rows set the transaction to PENDING_APPROVAL (the old submit-proof path),
    so both statuses are accepted when the session carries submitted proof."""
    s = await newest_session(db, tx.id, lock=True)
    # The new submit_proof sets SLIP_SUBMITTED; the old code set PENDING_APPROVAL.
    proof_tx_statuses = (TxStatus.SLIP_SUBMITTED, TxStatus.PENDING_APPROVAL)
    if (tx.status not in proof_tx_statuses or tx.cancelled_at is not None
            or s is None or s.status != PROOF_SUBMITTED):
        raise SecureLinkError(
            409, "not_awaiting_verification",
            "This deposit is not awaiting verification: the player has not submitted payment proof.")
    if s.proof_submitted_at is None or not (s.submitted_utr or "").strip() or not stored_proofs(s):
        raise SecureLinkError(409, "proof_missing", "No payment proof has been submitted.")
    s.status = COMPLETED
    s.verified_at = datetime.utcnow()
    s.verified_by = actor.name
    await log_access(db, s, EV_APPROVED, detail=f"approved by {actor.name}")
    return s


async def reject(db: AsyncSession, tx: Transaction, *, actor: User, reason: str) -> None:
    """The secure side of an Admin rejection (Reject / Flag High Risk): submitted proof is marked
    rejected, a still-usable link is revoked. A finalised deposit cannot be rejected again."""
    if tx.status in (TxStatus.DEPOSITED, TxStatus.COMPLETED, TxStatus.REJECTED,
                     TxStatus.SA_REJECTED, TxStatus.CANCELLED) or tx.cancelled_at is not None:
        raise SecureLinkError(409, "terminal", "This deposit is already finalised.")
    s = await newest_session(db, tx.id, lock=True)
    if s is None:
        return
    await expire_if_due(db, s, datetime.utcnow())
    if s.status == PROOF_SUBMITTED:
        s.status = REJECTED
        s.verified_at = datetime.utcnow()
        s.verified_by = actor.name
        s.verify_remark = reason
        await log_access(db, s, EV_REJECTED, detail=f"rejected by {actor.name}")
    elif s.status == ACTIVE:
        _mark_revoked(s, by=actor.name, reason="deposit rejected")
        await log_access(db, s, EV_REVOKED, detail="deposit rejected")


async def cancel_by_merchant(db: AsyncSession, tx: Transaction, *, actor: User, reason: str) -> None:
    """Invalidate the link of a deposit the merchant is cancelling, in the caller's database
    transaction. Refused once the player has submitted proof or the deposit is finalised: money may
    already have moved, so only the Admin may close it."""
    refused = SecureLinkError(
        409, "not_cancellable",
        "This deposit can no longer be cancelled: payment proof is with Clari5Pay "
        "or the deposit is finalised.")
    if tx.cancelled_at is not None:
        raise SecureLinkError(409, "cancelled", "This deposit has already been cancelled.")
    if tx.status not in ASSIGNABLE_TX:
        raise refused
    s = await newest_session(db, tx.id, lock=True)
    if s is None:
        return                                  # delivery failed: there is no link to invalidate
    if s.status in SETTLED:
        raise refused
    if s.status == ACTIVE:
        _mark_revoked(s, by=actor.name, reason=f"cancelled by merchant: {reason}")
        await log_access(db, s, EV_REVOKED, detail=f"cancelled by merchant: {reason}"[:255])
        await notify_admins(db, f"{tx.ref}: secure deposit cancelled by merchant — link revoked", "⚠️")


def _mark_revoked(session: SecurePaymentSession, *, by: str, reason: str) -> None:
    session.status = REVOKED
    session.revoked_at = datetime.utcnow()
    session.revoked_by = by
    session.revoke_reason = reason


# ── Internal helpers ───────────────────────────────────────────────────────────────────────────
async def _record_attempt(
    db: AsyncSession, session: SecurePaymentSession, detail: str, *,
    ip: Optional[str], user_agent: Optional[str],
) -> None:
    """Audit row + Admin alert for a refused player request. The route commits these before it
    returns the error (see ``_deny`` in the routes)."""
    await log_access(db, session, EV_UNAUTH, success=False, ip=ip, user_agent=user_agent,
                     detail=detail)
    await notify_admins(
        db, f"Suspicious access blocked · Deposit {await _tx_ref(db, session)} · "
            f"Player {session.player_reference} ({detail})", "⚠️")


def stored_proofs(session: SecurePaymentSession) -> list:
    try:
        refs = json.loads(session.submitted_proofs or "[]")
    except (ValueError, TypeError):
        return []
    return [r for r in refs if r] if isinstance(refs, list) else []


async def _tx(db: AsyncSession, session: SecurePaymentSession) -> Optional[Transaction]:
    return (await db.execute(
        select(Transaction).where(Transaction.id == session.transaction_id)
    )).scalar_one_or_none()


async def _tx_ref(db: AsyncSession, session: SecurePaymentSession) -> str:
    tx = await _tx(db, session)
    return tx.ref if tx else f"#{session.transaction_id}"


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


def link_url(session: SecurePaymentSession) -> Optional[str]:
    """The player URL, rebuilt by decrypting the recoverable token. None without a token AND when the sealed copy cannot be opened (missing/rotated key or tampered ciphertext)
    — in that case the merchant/Admin sees no link and an Admin must reissue; a token is NEVER
    silently regenerated here (the lookup hash and device binding would no longer match)."""
    if not session.link_token:
        return None
    raw = sl.decrypt_token(session.link_token)
    if not raw:
        return None
    base = (settings.SECURE_LINK_BASE_URL or "").rstrip("/")
    # The token rides in the URL FRAGMENT, which a browser never sends to any server, so opening the
    # link cannot write it into a proxy or web-server access log, or into a Referer header.
    return f"{base}/pay#{raw}"


def serialize_admin(
    session: SecurePaymentSession, tx: Optional[Transaction], *, with_details: bool,
    newest: bool = True,
) -> dict:
    """The Admin's view of one session (monitor + deposit screen). Never carries the link itself;
    ``with_details`` adds the bank snapshot, the player's UTR and presigned proof URLs."""
    out = {
        "id": session.id,
        "ref": tx.ref if tx else None,
        "txId": f"TXN{tx.id:03d}" if tx else None,
        "merchantName": tx.merchant_name if tx else None,
        "paymentMethod": tx.deposit_type if tx else None,
        "playerReference": session.player_reference,
        "amount": session.amount,
        "status": effective_status(session),
        "superseded": not newest,
        "txStatus": getattr(tx.status, "value", None) if tx else None,
        "createdAt": _iso(session.created_at),
        "expiresAt": _iso(session.expires_at),
        "openingCount": session.opening_count,
        "maxOpenings": session.max_openings,
        "firstAccessAt": _iso(session.first_access_at),
        "lastAccessAt": _iso(session.last_access_at),
        "proofSubmitted": session.proof_submitted_at is not None,
        "proofSubmittedAt": _iso(session.proof_submitted_at),
        "revokedAt": _iso(session.revoked_at),
        "revokedBy": session.revoked_by,
        "revokeReason": session.revoke_reason,
        "verifiedAt": _iso(session.verified_at),
        "verifiedBy": session.verified_by,
        "verifyRemark": session.verify_remark,
        "deviceBound": session.device_hash is not None,
    }
    if with_details:
        out["accountRef"] = session.account_ref
        out["bankDetails"] = json.loads(session.account_snapshot or "{}")
        out["utr"] = session.submitted_utr
        # Presigned, admin-only URLs for the player's screenshots (private S3).
        out["proofs"] = [u for u in (storage.resolve_value(r) for r in stored_proofs(session)) if u]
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
