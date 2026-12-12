from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from contextlib import asynccontextmanager
from app.core.config import settings, validate_security_config
from app.db.session import engine, Base
from app.db.migrate import ensure_schema
from app.api.routes import auth, users, transactions, ai, accounts, support, notifications, system_logs, bank_accounts, news, admin_upis, blogs, risk, whatsapp, active_users, support_management, kyc, telegram, secure_payments
from app.api.routes import automation


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Refuse to start a protected (production/demo) environment on an unsafe JWT secret. Raises a
    # clear, non-sensitive InsecureConfigurationError before anything else runs; local development
    # is unaffected. See app/core/config.validate_security_config.
    validate_security_config(settings)
    # Create tables on startup (use Alembic in production)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    # Reconcile new columns / enum values on already-seeded databases.
    await ensure_schema(engine)
    # Install the WhatsApp notification hook (no-op unless WHATSAPP_* is configured).
    from app.services.whatsapp import install_whatsapp_hook
    install_whatsapp_hook()
    # Idempotently seed the blog module (categories + sample posts) — no-op once present.
    from app.db.session import AsyncSessionLocal
    from app.db.seed import seed_blog
    async with AsyncSessionLocal() as db:
        await seed_blog(db)
        await db.commit()
    # Purge expired logout-revocation rows (their tokens are already invalid by expiry, so the
    # rows are dead weight). Advisory cleanup only — never blocks boot.
    try:
        from app.core.revocation import purge_expired
        async with AsyncSessionLocal() as db:
            removed = await purge_expired(db)
            await db.commit()
        if removed:
            import logging
            logging.getLogger("clari5pay.startup").info("purged %d expired token-revocation row(s)", removed)
    except Exception:  # noqa: BLE001 — cleanup must never stop the app booting
        import logging
        logging.getLogger("clari5pay.startup").exception("token-revocation purge failed")
    # Report, at boot, whether the withdrawal allocation engine can actually place a payout.
    # Highest Debit is a hard daily limit and an account without one is never chosen, so a
    # database whose accounts are all unconfigured allocates nothing and sends every withdrawal to
    # the Admin exception queue. That failure is silent from the outside — each request looks like
    # an ordinary "no eligible account" — so it is stated once here, plainly, at startup. Advisory
    # only: it never blocks boot, and a failure to compute it is not worth refusing to serve over.
    try:
        from app.services.withdrawal_allocation import payout_readiness
        async with AsyncSessionLocal() as db:
            ready = await payout_readiness(db)
        import logging
        log = logging.getLogger("clari5pay.startup")
        if ready["activeTotal"] and not ready["canAllocate"]:
            # Deliberately reports the ENGINE's count and the reason each account was refused. The
            # old message blamed missing limits alone, which was wrong whenever the real problem
            # was an empty account — and sent operators to configure a limit that already existed.
            log.error(
                "WITHDRAWAL ALLOCATION DISABLED: none of the %d active payout accounts can pay a "
                "withdrawal, so every request will become an exception. Reasons: %s. "
                "GET /api/accounts/payout-readiness explains each one.",
                ready["activeTotal"],
                ", ".join(f"{ref}={why}"
                          for ref, why in list(ready["ineligibleActiveReasons"].items())[:10])
                or "none reported")
        elif ready["activeTotal"]:
            log.info(
                "Withdrawal allocation ready: %d of %d active payout account(s) usable across "
                "%d bank(s), ₹%.2f combined usable capacity.",
                ready["eligibleAccounts"], ready["activeTotal"], ready["eligibleBanks"],
                ready["totalUsableCapacity"])
            if ready["needsConfiguration"]:
                log.warning(
                    "Withdrawal allocation: %d payout account(s) still need a daily Highest Debit "
                    "decision (%s). GET /api/accounts/payout-readiness explains each one.",
                    ready["needsConfiguration"], ", ".join(ready["needsConfigurationRefs"][:10]))
    except Exception:  # noqa: BLE001 — a readiness report must never stop the app booting
        import logging
        logging.getLogger("clari5pay.startup").exception("debit limit readiness check failed")
    yield
    await engine.dispose()


app = FastAPI(
    title="Clari5Pay API",
    description="Secure PSP Platform Backend — FastAPI + PostgreSQL + Redis + Claude AI",
    version="1.0.0",
    lifespan=lifespan,
)

# Compress responses (large JSON lists shrink a lot over the wire).
app.add_middleware(GZipMiddleware, minimum_size=500)

app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        settings.FRONTEND_ORIGIN,
        # Production portals (served same-origin via the nginx /api proxy; listed
        # here so any cross-portal browser request is also allowed).
        "https://win365jackpot.com",
        "https://app.win365jackpot.com",
        "https://admin.win365jackpot.com",
        "https://sa.win365jackpot.com",
        "https://support.win365jackpot.com",
        # Demo/UAT portals (separate EC2 + RDS; harmless to also allow here).
        "https://demo.win365jackpot.com",
        # Canonical merchant hostname (2026-12-11 subdomain migration, nested under .demo. so the
        # Merchant Device Exclusion cookie can be scoped to demo only — see MERCHANT_DEVICE_COOKIE_
        # DOMAIN in config.py). The old demo-merchant.win365jackpot.com entry is kept for backward
        # compatibility; remove only in a separate, later cleanup.
        "https://merchant.demo.win365jackpot.com",
        "https://demo-merchant.win365jackpot.com",
        "https://demo-admin.win365jackpot.com",
        "https://demo-sa.win365jackpot.com",
        "https://demo-support.win365jackpot.com",
        "http://localhost:3000", "http://localhost:3001", "http://localhost:3002",
        "http://localhost:5173", "http://localhost:5174",
    ],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(auth.router)
app.include_router(users.router)
app.include_router(transactions.router)
app.include_router(accounts.router)
app.include_router(admin_upis.router)
app.include_router(automation.router)
app.include_router(bank_accounts.router)
app.include_router(support.router)
app.include_router(notifications.router)
app.include_router(system_logs.router)
app.include_router(system_logs.audit_router)
app.include_router(news.router)
app.include_router(blogs.router)
app.include_router(risk.router)
app.include_router(ai.router)
app.include_router(whatsapp.router)
app.include_router(active_users.router)
app.include_router(support_management.router)
app.include_router(kyc.router)
app.include_router(telegram.router)
# Secure Payment Links (player-facing bank-detail distribution). Mounted always; every endpoint
# 404s unless SECURE_LINKS_ENABLED=true, so a stack that has not opted in exposes no surface.
app.include_router(secure_payments.router)
app.include_router(secure_payments.admin_router)



@app.exception_handler(RequestValidationError)
async def _validation_error(request: Request, exc: RequestValidationError):
    """Player-facing Secure Payment endpoints answer a malformed request with ONE plain, safe
    sentence. FastAPI's default 422 carries ``detail`` as a list of objects that echoes the request
    ``input`` (the bearer token, a multi-MB screenshot) and that a page rendering ``detail`` as text
    cannot display. Every other route keeps FastAPI's standard response untouched."""
    if request.url.path.startswith("/api/secure-payments"):
        resp = JSONResponse(
            status_code=422,
            content={"detail": "The submission was not in the expected format. "
                               "Please reload the page and try again."})
        resp.headers["Cache-Control"] = "no-store"
        return resp
    return await request_validation_exception_handler(request, exc)


# Demo/UAT-only admin tools (e.g. POST /api/demo/reset). Not imported/mounted at all
# unless ENVIRONMENT=demo, so the route is a 404 on Production regardless of auth.
if settings.is_demo:
    from app.api.routes import demo_admin
    app.include_router(demo_admin.router)

# Agent Management (Non-EPS agents) — demo-gated while the module is built out across phases,
# matching the demo-gated Merchant-portal menu. A 404 on Production regardless of auth.
if settings.is_demo:
    from app.api.routes import (
        admin_agent_txns, agents, agent_accounts, agent_assignment, agent_dashboard,
        agent_transactions, agent_txns,
    )
    app.include_router(agents.router)
    app.include_router(agent_accounts.router)
    app.include_router(agent_assignment.router)
    app.include_router(agent_dashboard.router)
    app.include_router(agent_transactions.router)
    # Isolated Agent Transaction subsystem (operator deposit/withdrawal/manage) — separate ledger.
    app.include_router(agent_txns.router)
    # Admin Portal → Agent Management: READ-ONLY monitoring over that same ledger. GET-only and
    # Admin-gated; it grants no write access to any agent transaction.
    app.include_router(admin_agent_txns.router)


@app.get("/health")
async def health():
    return {"status": "ok", "service": "Clari5Pay API", "environment": settings.ENVIRONMENT}
