import logging

from fastapi import Depends, HTTPException, Request, Response, status
from fastapi.security import OAuth2PasswordBearer
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select
from app.core import merchant_device as mdev
from app.core.config import settings
from app.core.security import decode_token, token_version_matches, token_jti
from app.core.revocation import is_jti_revoked
from app.db.session import get_db
from app.models.models import User, UserRole

oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/api/auth/login")

logger = logging.getLogger(__name__)

# Roles the Merchant Device Exclusion feature cares about. Support agents have their own, separate
# access surface and are not part of the deposit/secure-link workflow, so they are left alone.
_DEVICE_EXCLUSION_ROLES = (UserRole.MERCHANT, UserRole.ADMIN, UserRole.SUPER_ADMIN)


async def _ensure_merchant_device_registered(
    db: AsyncSession, request: Request, response: Response, user: User,
) -> None:
    """Fallback registration path for sessions that authenticated before this feature existed, or
    whose browser's marker cookie was otherwise never set — covers every already-logged-in merchant
    /admin on their very next ordinary request, with no new login and no forced logout.

    Cheap in the common case: once the marker cookie is present AND it matches a row in THIS
    environment's database, this does nothing at all (no write) on every subsequent request from
    that browser. The cookie's mere presence is deliberately NOT enough to skip registration — a
    cookie minted by a different environment (e.g. a browser that also has a Demo-issued marker, if
    cookie domains were ever misconfigured to overlap) would otherwise silently prevent this
    environment from ever registering that device, since `mdev.register` would just be skipped.
    Validating against this environment's own table closes that gap. Registration failing must
    never break authentication, so any error here is logged and swallowed — this is intentionally
    fail-OPEN (worst case: the device registers a little later), unlike the player-side exclusion
    check in app/services/secure_payments.py, which fails CLOSED.
    """
    existing = request.cookies.get(mdev.COOKIE_NAME)
    if existing and await mdev.is_registered(db, existing):
        return
    result = await mdev.register(db, existing_marker=existing, user_id=user.id)
    if result.issued_marker:
        response.set_cookie(
            key=mdev.COOKIE_NAME, value=result.issued_marker,
            max_age=settings.MERCHANT_DEVICE_COOKIE_DAYS * 86400, path="/",
            domain=(settings.MERCHANT_DEVICE_COOKIE_DOMAIN or None),
            httponly=True, secure=settings.SECURE_COOKIE_SECURE, samesite="strict",
        )


async def get_current_user(
    token: str = Depends(oauth2_scheme),
    db: AsyncSession = Depends(get_db),
    request: Request = None,
    response: Response = None,
) -> User:
    credentials_exception = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Could not validate credentials",
        headers={"WWW-Authenticate": "Bearer"},
    )
    payload = decode_token(token)
    if payload is None:
        raise credentials_exception
    user_id: int = payload.get("sub")
    if user_id is None:
        raise credentials_exception

    result = await db.execute(select(User).where(User.id == int(user_id)))
    user = result.scalar_one_or_none()
    if user is None or not user.active:
        raise credentials_exception
    # Revocation check (SEC-002). The token asserts the token_version it was minted with;
    # incrementing that column on the user invalidates every token issued before. A token with
    # no `ver` claim reads as 0 and still matches a default row, so sessions that predate this
    # feature keep working. NOTE: the support WebSocket (support.py) authenticates on its own
    # code path and performs the same check — both must stay in step.
    if not token_version_matches(payload, user):
        raise credentials_exception
    # Per-session revocation (logout): a token whose `jti` has been denylisted is rejected, even
    # though its signature and version are still valid. A token with no `jti` (minted before this
    # feature) is never revocable here and passes — logout-all / password change still cover it
    # via token_version above. The support WebSocket performs the same check on its own path.
    if await is_jti_revoked(db, token_jti(payload)):
        raise credentials_exception

    # `request`/`response` are FastAPI's special injected types: every normal `Depends(get_current_
    # user)` call site receives real objects for them regardless of this default, so this only runs
    # when they are genuinely unavailable (the one manual, non-DI call in transactions.py, which
    # supplies neither).
    if settings.secure_links_enabled and request is not None and response is not None \
            and user.role in _DEVICE_EXCLUSION_ROLES:
        try:
            await _ensure_merchant_device_registered(db, request, response, user)
        except Exception:
            logger.exception("Merchant device registration failed for user %s", user.id)
    return user


async def get_current_admin(current_user: User = Depends(get_current_user)) -> User:
    if current_user.role not in (UserRole.ADMIN, UserRole.SUPER_ADMIN):
        raise HTTPException(status_code=403, detail="Admin access required")
    return current_user


async def get_current_super_admin(current_user: User = Depends(get_current_user)) -> User:
    if current_user.role != UserRole.SUPER_ADMIN:
        raise HTTPException(status_code=403, detail="Super Admin access required")
    return current_user


async def get_current_merchant(current_user: User = Depends(get_current_user)) -> User:
    if current_user.role != UserRole.MERCHANT:
        raise HTTPException(status_code=403, detail="Merchant access required")
    return current_user


async def get_current_support(current_user: User = Depends(get_current_user)) -> User:
    if current_user.role != UserRole.SUPPORT_AGENT:
        raise HTTPException(status_code=403, detail="Support agent access required")
    return current_user


# Merchant access roles allowed read-only oversight of the whole transaction feed.
OVERSIGHT_MERCHANT_ROLES = ("SUPERVISOR", "MANAGER")


async def get_transactions_overseer(current_user: User = Depends(get_current_user)) -> User:
    """Read-only, system-wide transaction visibility.

    Granted to Admins/Super Admins, and to MERCHANT users whose merchant_role is an
    oversight role (Supervisor / Manager). Used only for *viewing* — it never grants
    the ability to complete (mark deposited / complete) a transaction.
    """
    if current_user.role in (UserRole.ADMIN, UserRole.SUPER_ADMIN):
        return current_user
    if (
        current_user.role == UserRole.MERCHANT
        and str(current_user.merchant_role or "").upper() in OVERSIGHT_MERCHANT_ROLES
    ):
        return current_user
    raise HTTPException(status_code=403, detail="Oversight access required")


def _is_merchant_role(user: User, role: str) -> bool:
    return user.role == UserRole.MERCHANT and str(user.merchant_role or "").upper() == role


async def get_current_supervisor(current_user: User = Depends(get_current_user)) -> User:
    """A MERCHANT user whose merchant_role is SUPERVISOR — the deposit review gate.
    Supervisors review (approve/reject/resubmit) but never complete a transaction."""
    if not _is_merchant_role(current_user, "SUPERVISOR"):
        raise HTTPException(status_code=403, detail="Supervisor access required")
    return current_user


async def get_current_manager(current_user: User = Depends(get_current_user)) -> User:
    """A MERCHANT user whose merchant_role is MANAGER — the withdrawal review gate.
    Managers review (approve/reject/resubmit) but never complete a transaction."""
    if not _is_merchant_role(current_user, "MANAGER"):
        raise HTTPException(status_code=403, detail="Manager access required")
    return current_user


# Merchant roles permitted to OPEN the KYC Update module. Data Operator (DEO) performs the
# verifications; Supervisor and Manager have read-only access (history + details).
KYC_MERCHANT_ROLES = ("SUPERVISOR", "MANAGER", "DEO")
# Merchant roles permitted to PERFORM a verification (Aadhaar / PAN / Passport / OCR).
KYC_VERIFIER_ROLES = ("DEO",)


async def get_current_kyc_user(current_user: User = Depends(get_current_user)) -> User:
    """MERCHANT users whose merchant_role is Data Operator, Supervisor or Manager — the only
    roles allowed to access the KYC Update module. Every other role is rejected with 403.

    This is the READ gate: it guards the history, record detail and membership lookup. Running a
    verification additionally requires ``get_current_kyc_verifier`` below.

    Admins are also allowed through — read-only, system-wide oversight of every merchant's KYC
    history (the query scope widens for them in ``kyc.py`` via ``_kyc_scope``). They never pass
    ``get_current_kyc_verifier``, so they can view but never run a verification.
    """
    if current_user.role == UserRole.ADMIN:
        return current_user
    if (
        current_user.role == UserRole.MERCHANT
        and str(current_user.merchant_role or "").upper() in KYC_MERCHANT_ROLES
    ):
        return current_user
    raise HTTPException(status_code=403, detail="KYC access requires a Data Operator, Supervisor or Manager role")


async def get_current_kyc_admin(current_user: User = Depends(get_current_user)) -> User:
    """ADMIN users only — the gate on the uploaded OCR document (view / download).

    Strictly narrower than ``get_current_kyc_user``: the identity document a member handed over is
    exposed to the Admin Portal alone. Every Merchant Portal role — Data Operator, Supervisor,
    Manager, DEO and any other — is rejected here even though they may read the same record's
    history and details.
    """
    if current_user.role == UserRole.ADMIN:
        return current_user
    raise HTTPException(status_code=403, detail="Viewing the uploaded KYC document requires Admin access")


async def get_current_kyc_verifier(current_user: User = Depends(get_current_user)) -> User:
    """MERCHANT users whose merchant_role is Data Operator — the only role that may RUN a KYC
    verification. Supervisor and Manager keep read-only access via ``get_current_kyc_user``."""
    if (
        current_user.role == UserRole.MERCHANT
        and str(current_user.merchant_role or "").upper() in KYC_VERIFIER_ROLES
    ):
        return current_user
    raise HTTPException(status_code=403, detail="Performing a KYC verification requires a Data Operator role")


# Merchant roles permitted to use the Agent Management module (Non-EPS agents).
AGENT_MERCHANT_ROLES = ("SUPERVISOR", "MANAGER")


async def get_current_agent_manager(current_user: User = Depends(get_current_user)) -> User:
    """MERCHANT users whose merchant_role is Supervisor or Manager — the only roles allowed to
    manage Non-EPS Agents (Agent Management module). Every other role is rejected with 403."""
    if (
        current_user.role == UserRole.MERCHANT
        and str(current_user.merchant_role or "").upper() in AGENT_MERCHANT_ROLES
    ):
        return current_user
    raise HTTPException(status_code=403, detail="Agent Management requires a Supervisor or Manager role")


# ── Isolated Agent Transaction subsystem (operator workflow) ──────────────────────
# Merchant roles that may access the Agent Transaction module at all (overview + their own
# workflow tabs). Data Operator = "DEO". Fine-grained per-action gating (create/manage/approve)
# is enforced in the route layer via agent_role_in() below.
AGENT_TXN_ROLES = ("SUPERVISOR", "MANAGER", "DEO", "DEPOSIT_OPERATOR", "WITHDRAWAL_OPERATOR")


def agent_role_in(user: User, allowed: tuple[str, ...]) -> bool:
    """True when `user` is a MERCHANT whose merchant_role is in `allowed` — the building block for
    per-capability checks (deposit/withdrawal/manage/approve) inside the Agent Transaction routes."""
    return user.role == UserRole.MERCHANT and str(user.merchant_role or "").upper() in allowed


async def get_current_agent_operator(current_user: User = Depends(get_current_user)) -> User:
    """Base access to the isolated Agent Transaction module — any of Supervisor / Manager /
    Data Operator (DEO) / Deposit Operator / Withdrawal Operator. Read/overview endpoints use this;
    write endpoints additionally check the specific capability with agent_role_in()."""
    if agent_role_in(current_user, AGENT_TXN_ROLES):
        return current_user
    raise HTTPException(status_code=403, detail="Agent Transaction access requires an operator or manager role")
