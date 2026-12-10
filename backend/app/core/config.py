from pydantic import Field, AliasChoices
from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    DATABASE_URL: str = "postgresql+asyncpg://postgres:password@localhost:5432/clari5pay"
    REDIS_URL: str = "redis://localhost:6379"
    SECRET_KEY: str = "changeme-super-secret-jwt-key-at-least-32-chars"
    ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 1440
    # Admin & Super Admin have no inactivity/session timeout — their token is effectively
    # non-expiring (10 years) so they stay signed in until they explicitly log out or their
    # account is deactivated (token revocation). Merchant/Support roles keep the value above.
    ADMIN_TOKEN_EXPIRE_DAYS: int = 3650
    ANTHROPIC_API_KEY: str = ""
    FRONTEND_ORIGIN: str = "http://localhost:3000"

    # ── AWS RDS connection (used when DB_HOST is set) ──
    DB_SSL: bool = False                 # set true for RDS (encrypts the connection)
    USE_IAM_AUTH: bool = False           # true = IAM token auth (advanced; needs AWS keys)
    DB_HOST: str = ""                    # RDS endpoint; blank = use DATABASE_URL (local)
    DB_PORT: int = 5432
    DB_NAME: str = "postgres"
    DB_USER: str = "postgres"
    DB_PASSWORD: str = ""                # RDS master password (raw value, no escaping)
    AWS_REGION: str = "eu-north-1"

    # ── Object storage for uploaded proof/bank images (see S3_IMAGE_MIGRATION.md) ──
    # "db" keeps every upload as a base64 data URL in its column, exactly as before; "s3"
    # uploads to S3_BUCKET and stores only a key. The default is deliberately "db" so that
    # deploying this code changes NOTHING until an operator opts in with a bucket configured.
    STORAGE_BACKEND: str = "db"          # "db" | "s3"
    S3_BUCKET: str = ""                  # required when STORAGE_BACKEND="s3"
    # Region of the bucket. Falls back to AWS_REGION, whose default (eu-north-1) does NOT match
    # this deployment — production runs in ap-south-1 — so set this explicitly.
    S3_REGION: str = ""
    S3_PREFIX: str = "uploads"           # key namespace inside the bucket
    S3_URL_TTL: int = 900                # presigned GET lifetime, seconds (15 min)

    # ── 14-day archive (eligible S3 attachments → persistent Docker-host volume) ──
    # COPY-AND-VERIFY ONLY: the worker never deletes an S3 original. Everything here defaults to a
    # safe, inert state, exactly like STORAGE_BACKEND: deploying the code changes NOTHING until an
    # operator both enables it and turns off the dry run. See ARCHIVE_PHASE2_DESIGN.md.
    #   ARCHIVE_ENABLED     — master switch. Off → the worker refuses to run and the detail view's
    #                         archive-aware resolution is skipped (byte-for-byte today's behaviour).
    #   ARCHIVE_VOLUME_PATH — the persistent Docker named volume mounted into the container.
    #   ARCHIVE_AFTER_DAYS  — retention window; files of terminal txns older than this are eligible.
    #   ARCHIVE_DRY_RUN     — default true; the worker reports sizes/counts and writes nothing until
    #                         this is explicitly set false.
    #   ARCHIVE_PREFIX      — key namespace in the volume (reuses the S3 key verbatim by default).
    ARCHIVE_ENABLED: bool = False
    ARCHIVE_VOLUME_PATH: str = "/archive"
    ARCHIVE_AFTER_DAYS: int = 14
    ARCHIVE_DRY_RUN: bool = True
    ARCHIVE_PREFIX: str = "uploads"

    # ── Connection-pool sizing (env-configurable so a stack can be tuned — e.g. when running
    # multiple uvicorn workers — without a code change). Defaults preserve the single-worker
    # values. IMPORTANT: each uvicorn worker gets its OWN pool, so keep
    # (DB_POOL_SIZE + DB_MAX_OVERFLOW) × worker_count < the database's max_connections. ──
    DB_POOL_SIZE: int = 20               # base persistent connections per worker
    DB_MAX_OVERFLOW: int = 30            # extra burst connections per worker
    DB_POOL_TIMEOUT: int = 10            # seconds a request waits for a free connection before failing

    # ── Which stack this process is: "production" | "demo". Unset → "production", so
    # Production's .env never needs to change. Gates the demo-only reset endpoint, the
    # [DEMO] email subject prefix, and is echoed on /health for deploy verification. ──
    ENVIRONMENT: str = "production"

    # Merchant "Send To Approval" (Authorized Approver) — now GA on Production as well as Demo.
    # Kill-switch: set SEND_TO_APPROVAL_ENABLED=false in the env to turn the merchant feature off
    # without a code change. Does NOT affect the Agent module (separately demo-gated).
    SEND_TO_APPROVAL_ENABLED: bool = True

    # ── Secure Payment Links (player-facing bank-detail distribution) ──
    # A merchant raises a deposit and gets back only a Clari5Pay-hosted link; the PLAYER opens it
    # on a Clari5Pay domain, is shown the receiving bank details (device-bound, max N openings,
    # TTL-minute validity), submits a UTR + screenshot, and an Admin manually verifies. The
    # merchant never sees bank details, proof images or tokens. OFF by default so deploying this
    # code changes NOTHING until an operator opts in (mirrors STORAGE_BACKEND / archive). When
    # disabled the create + player endpoints return a clean 404 and the portal nav items hide.
    SECURE_LINKS_ENABLED: bool = False
    # Public base URL the player link is built on, e.g. "https://secure.clari5pay.in". When empty
    # the link is returned as a relative "/pay#{token}" path (useful in local/dev).
    SECURE_LINK_BASE_URL: str = ""
    SECURE_LINK_TTL_MINUTES: int = 15          # link validity from creation
    SECURE_LINK_MAX_OPENINGS: int = 3          # successful payment-page accesses before block
    # Refresh-debounce: a re-activation from the SAME bound device within this many seconds is a
    # page refresh, not a new opening, so it does not consume the opening limit.
    SECURE_LINK_REFRESH_GRACE_SECONDS: int = 45
    # Set the device-binding / CSRF cookies with the Secure flag (HTTPS-only). Keep true in every
    # real deployment; a local HTTP dev box may set it false so the cookie is accepted over http.
    SECURE_COOKIE_SECURE: bool = True
    # Authenticated-encryption key (Fernet — urlsafe-base64, 32 bytes) that seals the RECOVERABLE
    # link token stored on the session so an authorized merchant/Admin can re-copy the payment URL.
    # The SHA-256 token_hash remains the authoritative lookup key; this key only protects the
    # recoverable copy AT REST. Kept OUT of PostgreSQL and supplied via the environment exactly like
    # SECRET_KEY / DB_PASSWORD. Empty -> tokens are stored as before (plaintext) so local dev and the
    # test suite work with no key; a real deployment that turns SECURE_LINKS_ENABLED on MUST set it
    # (enforced for protected environments in validate_security_config). Never returned by any API.
    # Generate one with:
    #   python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
    SECURE_LINK_ENC_KEY: str = ""

    # ── Merchant Device Exclusion (Secure Payment Links hardening) ──
    # A browser/device that has ever authenticated as a Merchant/Admin/Super Admin is marked with a
    # long-lived cookie (see app/core/merchant_device.py) and is refused the player-side secure-link
    # endpoints on that same device, even after logout. Domain empty = host-only cookie (safe default
    # for local/dev, where there is no shared registrable domain to scope it to). A real deployment
    # with the merchant portal and the player pay-page on sibling subdomains of the SAME parent
    # domain must set this to ".<parent-domain>" so one cookie covers both origins.
    MERCHANT_DEVICE_COOKIE_DOMAIN: str = ""
    # Deliberately independent of the JWT session lifetime (ACCESS_TOKEN_EXPIRE_MINUTES /
    # ADMIN_TOKEN_EXPIRE_DAYS): the device marker must outlive logout, so the block is not undone by
    # signing out and back in.
    MERCHANT_DEVICE_COOKIE_DAYS: int = 365

    # ── Merchant bank-detail redaction (legacy deposit flow) ──
    # When true, the shared transaction serializer strips receiving-bank details, bank images,
    # admin UPI/reference, allocation snapshot, the player/deposit UTR and the admin-attached account
    # image from every MERCHANT-role response (owning merchants AND Supervisor/Manager oversight);
    # Admin and Super Admin keep full access, and the merchant's OWN uploaded proof/reference is
    # preserved. Scoped to deposit rows so merchant withdrawal/settlement payout views are untouched.
    # OFF by default so nothing changes until the Secure Payment Links workflow has replaced the
    # legacy account-image delivery. Server-side authorization control — never a frontend-only toggle.
    MERCHANT_BANK_REDACTION: bool = False

    # ── Rate limits for sensitive / costly endpoints (max requests per 60-second window) ──
    # Per authenticated user (see app/core/ratelimit.rate_limit_user). Env-tunable so a stack can
    # be adjusted without a code change. Defaults sit well ABOVE normal interactive use so genuine
    # retries and bursts are never blocked, while still capping automated abuse and the cost of
    # money-moving workflows, paid KYC provider calls, and AI model usage. A limiter is a coarse
    # abuse/cost guard only — it never replaces authorization, balance/limit checks or idempotency.
    RL_DEPOSIT_PER_MIN: int = 30         # merchant deposit-request creation
    RL_WITHDRAWAL_PER_MIN: int = 20      # merchant withdrawal-request creation
    RL_SETTLEMENT_PER_MIN: int = 20      # settlement-request creation
    RL_APPROVAL_PER_MIN: int = 60        # approve / reject / complete / mark-done review actions
    RL_KYC_PER_MIN: int = 15             # KYC verification calls (hit a paid third-party provider)
    RL_AI_PER_MIN: int = 20              # AI chat (incurs model usage cost)

    # ── Login / password-reset OTP ──
    OTP_EXPIRE_MINUTES: int = 15
    # SMTP — when SMTP_HOST is set, OTPs are emailed for real (production).
    # When it's empty (local dev), the OTP is logged to the server console and
    # returned to the client so it can be tested without an email server.
    # Sender defaults target the noreplyclari5pay@gmail.com Gmail account; the App
    # Password (SMTP_PASSWORD) must come from the environment — never hardcode it here.
    # Env var names accept both the canonical SMTP_* keys and the EMAIL_FROM /
    # SMTP_USERNAME aliases. SMTP_HOST stays empty by default so local dev (no SMTP)
    # keeps logging the OTP to the console / returning it to the client; production
    # sets SMTP_HOST=smtp.gmail.com via the environment.
    SMTP_HOST: str = ""
    SMTP_PORT: int = 587
    SMTP_USER: str = Field(
        default="noreplyclari5pay@gmail.com",
        validation_alias=AliasChoices("SMTP_USER", "SMTP_USERNAME"),
    )
    SMTP_PASSWORD: str = ""
    SMTP_FROM: str = Field(
        default="noreplyclari5pay@gmail.com",
        validation_alias=AliasChoices("SMTP_FROM", "EMAIL_FROM"),
    )
    SMTP_TLS: bool = True

    # AWS SES — set EMAIL_BACKEND=ses to send OTP email through Amazon SES (boto3, API not SMTP).
    # Credentials come from the instance role / environment; no key is stored here. The sender
    # (SES_FROM, falling back to SMTP_FROM) must be a verified SES identity, and while the account
    # is in the SES sandbox the recipient must be verified too.
    EMAIL_BACKEND: str = "smtp"          # "smtp" | "ses"
    SES_REGION: str = ""                 # falls back to AWS_REGION; production is ap-south-1
    SES_FROM: str = ""
    SES_CONFIGURATION_SET: str = ""      # optional

    # ── WhatsApp notifications (internal users: Admin / Supervisor / Manager) ──
    # Provider-agnostic. When WHATSAPP_PROVIDER + WHATSAPP_TOKEN are set, in-app
    # notifications for eligible internal users are ALSO delivered to their phone.
    # Empty by default → feature inert (in-app notifications always still work).
    #   provider "meta"   → Meta WhatsApp Cloud API (WHATSAPP_TOKEN = access token,
    #                       WHATSAPP_PHONE_ID = phone-number ID). Business-initiated
    #                       messages need an approved template (WHATSAPP_TEMPLATE) —
    #                       free text only reaches users inside the 24h session window.
    #   provider "twilio" → Twilio (WHATSAPP_TOKEN = auth token, WHATSAPP_ACCOUNT_SID,
    #                       WHATSAPP_PHONE_ID = the from "whatsapp:+…" number).
    WHATSAPP_PROVIDER: str = ""          # "meta" | "twilio" | "" (disabled)
    WHATSAPP_API_URL: str = ""           # optional base-URL override
    WHATSAPP_TOKEN: str = ""             # Meta access token / Twilio auth token
    WHATSAPP_PHONE_ID: str = ""          # Meta phone-number ID / Twilio from-number
    WHATSAPP_ACCOUNT_SID: str = ""       # Twilio account SID (unused for Meta)
    WHATSAPP_TEMPLATE: str = ""          # approved template name (Meta) — optional
    WHATSAPP_LANG: str = "en"            # template language code (Meta)
    WHATSAPP_RETRIES: int = 2            # retry attempts on a failed send
    WHATSAPP_COMPANY_NAME: str = "Clari5Pay"
    WHATSAPP_VERIFY_TOKEN: str = ""      # Meta webhook verification token (delivery/read receipts)
    WHATSAPP_BUSINESS_NUMBER: str = ""   # display-only: the connected Business sender number
    WHATSAPP_BUSINESS_ACCOUNT_ID: str = ""  # Meta WABA id (display / future template mgmt)
    # ── Twilio business-initiated (production sender + Content Template) path ──
    # When a Content Template SID is set, Twilio sends via the approved template (ContentSid +
    # ContentVariables) instead of free text, so messages reach users OUTSIDE the 24h session
    # window (i.e. real users who never messaged first). Gated to demo (see whatsapp_use_template)
    # so production is untouched until deliberately enabled there.
    WHATSAPP_CONTENT_SID: str = ""              # Twilio Content Template SID ("HX…"), body = {{1}}
    WHATSAPP_MESSAGING_SERVICE_SID: str = ""    # optional Twilio Messaging Service SID ("MG…")

    # ── SMS notifications (Twilio) — mirror in-app notifications to SMS as well, reaching numbers
    # that have not joined WhatsApp. Reuses the same Twilio account (WHATSAPP_ACCOUNT_SID/TOKEN);
    # set SMS_FROM to a Twilio SMS-capable sender number to enable. Empty → SMS inert. ──
    SMS_FROM: str = ""                          # Twilio SMS-capable sender number (e.g. +16592187958)
    SMS_API_URL: str = ""                       # optional base-URL override

    # ── Telegram notifications — mirror in-app notifications to a Telegram bot. Set the bot token
    # (from @BotFather); recipients self-register by sending /start and sharing their phone number
    # via the bot — the webhook matches that number to their Clari5Pay account and links the chat,
    # so notifications then route to them automatically by role. Empty token → Telegram inert. ──
    TELEGRAM_BOT_TOKEN: str = ""
    # Optional shared secret set on Telegram's setWebhook (secret_token) and checked on every
    # incoming webhook call (X-Telegram-Bot-Api-Secret-Token header). Empty → check skipped.
    TELEGRAM_WEBHOOK_SECRET: str = ""

    # ── Support-outage alert (Support Availability → Telegram) ──
    # When every eligible Admin and Customer Support member becomes unavailable, ONE Telegram
    # alert is sent to the Super Admin(s) who have linked Telegram (see services/support_alerts).
    # Set this to a chat id — or a comma-separated list — to divert every outage alert THERE
    # instead: the safe test destination, so development and UAT never page a real Super Admin.
    # Empty → the alert routes to the linked Super Admin accounts. Server-side only; the chat id
    # and bot token are never returned by any API.
    SUPPORT_ALERT_TELEGRAM_CHAT_ID: str = ""

    # ── KYC verification (Melento.ai for Aadhaar/PAN/Passport/OCR + DigiLocker) ──
    # All empty by default → the KYC service layer stays inert: endpoints validate input
    # and return a clear "provider not configured yet" response, and the Merchant KYC
    # Update UI shows a graceful message. Credentials are supplied later via env ONLY
    # (never hardcoded); once set, only app/services/kyc.py's provider seams need filling.
    # Melento.ai UAT (staging) credentials drive the live Aadhaar (DigiLocker) + PAN integration.
    # MELENTO_VERIFY_BASE_URL is the in-verify-utils host used by generateUrl / getAadhaarDetails /
    # panVerification (distinct from MELENTO_BASE_URL).
    # Credentials are read from the environment ONLY — never hardcoded here. Empty by default so
    # the service layer stays inert (routes fail with a clean 503) until an operator supplies the
    # real values via env (e.g. .env on each box). See app/services/kyc.py and `kyc_configured`.
    MELENTO_API_KEY: str = ""
    MELENTO_API_ID: str = ""
    MELENTO_BASE_URL: str = "https://api.melento.ai"
    MELENTO_VERIFY_BASE_URL: str = "https://in-verify-utils.melento.ai"
    # Full endpoint URLs for every Melento verification API on the in-verify-utils host. All are
    # configurable via env so UAT↔Production is a pure config switch (no code change); the defaults
    # are the documented UAT endpoints.
    PAN_VERIFICATION_URL: str = "https://in-verify-utils.melento.ai/api/pan/panVerification"
    PASSPORT_VERIFICATION_URL: str = "https://in-verify-utils.melento.ai/api/passport/passportVerification"
    AADHAAR_GENERATE_URL: str = "https://in-verify-utils.melento.ai/api/digilocker/generateUrl"
    AADHAAR_DETAILS_URL: str = "https://in-verify-utils.melento.ai/api/digilocker/getAadhaarDetails"
    OCR_VERIFICATION_URL: str = "https://in-verify-utils.melento.ai/api/general-document/documentVerification"
    DIGILOCKER_CLIENT_ID: str = ""
    DIGILOCKER_CLIENT_SECRET: str = ""
    DIGILOCKER_BASE_URL: str = "https://api.digitallocker.gov.in"
    # Outbound timeouts (seconds) for the Melento verify calls. Kept short so that when the
    # provider is unresponsive the user gets a clean "verification service unavailable" error in
    # a few seconds instead of waiting the full retry budget. Tunable via env (no code change).
    MELENTO_CONNECT_TIMEOUT: float = 5.0
    MELENTO_READ_TIMEOUT: float = 10.0

    @property
    def email_configured(self) -> bool:
        if self.EMAIL_BACKEND.lower() == "ses":
            return bool(self.SES_FROM or self.SMTP_FROM)
        return bool(self.SMTP_HOST)

    @property
    def whatsapp_configured(self) -> bool:
        return bool(self.WHATSAPP_PROVIDER and self.WHATSAPP_TOKEN)

    @property
    def sms_configured(self) -> bool:
        return bool(self.SMS_FROM and self.WHATSAPP_ACCOUNT_SID and self.WHATSAPP_TOKEN)

    @property
    def telegram_configured(self) -> bool:
        return bool(self.TELEGRAM_BOT_TOKEN)

    @property
    def is_demo(self) -> bool:
        return self.ENVIRONMENT == "demo"

    @property
    def secure_links_enabled(self) -> bool:
        """Secure Payment Links feature is turned on for this stack."""
        return bool(self.SECURE_LINKS_ENABLED)

    @property
    def kyc_configured(self) -> bool:
        """Melento.ai credentials present → Aadhaar/PAN/Passport/OCR can call the provider."""
        return bool(self.MELENTO_API_ID and self.MELENTO_API_KEY)

    @property
    def digilocker_configured(self) -> bool:
        """DigiLocker OAuth credentials present → the DigiLocker flow can be initiated."""
        return bool(self.DIGILOCKER_CLIENT_ID and self.DIGILOCKER_CLIENT_SECRET)

    @property
    def whatsapp_use_template(self) -> bool:
        """Use Twilio's approved Content Template (business-initiated) path instead of free text.
        DEMO-ONLY guard: enabled only when this is the demo stack AND a Content Template SID is
        configured, so production keeps its current behaviour untouched."""
        return bool(self.is_demo and self.WHATSAPP_PROVIDER.lower() == "twilio" and self.WHATSAPP_CONTENT_SID)

    class Config:
        env_file = ".env"
        env_file_encoding = "utf-8"


settings = Settings()


# ── JWT / secret hardening (SEC) ────────────────────────────────────────────────────────────
# A protected environment (production / demo) must never run on the shipped placeholder secret,
# an empty secret, or a secret too short to be safe. This is validated at STARTUP (see
# main.py's lifespan), not at import, so importing this module — as the test suite does with the
# default values — never fails. Local development (any ENVIRONMENT other than production/demo)
# is deliberately left usable on the default so `uvicorn main:app` works out of the box.

# The secret shipped as the field default above; acceptable for local dev, rejected in prod/demo.
DEFAULT_DEV_SECRET_KEY = "changeme-super-secret-jwt-key-at-least-32-chars"
# Placeholder strings that appear in the committed .env.*.example templates — if one of these
# reaches a protected environment it means the operator never filled in a real value.
KNOWN_PLACEHOLDER_SECRETS = {
    DEFAULT_DEV_SECRET_KEY,
    "CHANGE_ME_generate_a_long_random_string",
}
# Environments whose misconfiguration must stop startup rather than serve insecurely.
PROTECTED_ENVIRONMENTS = {"production", "demo"}
# HS256 keys below this are brute-forceable; 32 chars is the documented minimum for this app.
MIN_SECRET_KEY_LENGTH = 32


class InsecureConfigurationError(RuntimeError):
    """Raised at startup when a protected environment is misconfigured.

    The message is always safe to log: it names WHAT is wrong and HOW to fix it, and never
    contains the secret value itself.
    """


def validate_security_config(s: "Settings" = settings) -> None:
    """Fail fast on an unsafe JWT secret in a protected (production/demo) environment.

    Rejects a missing/empty secret, the shipped default, any committed placeholder, and a secret
    shorter than ``MIN_SECRET_KEY_LENGTH``. A non-protected environment (local development) is left
    untouched so the default remains usable there. Never prints the configured secret.
    """
    env = (s.ENVIRONMENT or "").strip().lower()
    if env not in PROTECTED_ENVIRONMENTS:
        return
    key = s.SECRET_KEY or ""
    if not key.strip():
        raise InsecureConfigurationError(
            f"SECRET_KEY is not set for the '{env}' environment. Generate a unique value with "
            "`python -c \"import secrets; print(secrets.token_urlsafe(48))\"` and set SECRET_KEY "
            "via the environment."
        )
    if key in KNOWN_PLACEHOLDER_SECRETS:
        raise InsecureConfigurationError(
            f"SECRET_KEY is still a shipped placeholder in the '{env}' environment. Generate a "
            "unique value and set SECRET_KEY via the environment — do not reuse the demo secret."
        )
    if len(key) < MIN_SECRET_KEY_LENGTH:
        raise InsecureConfigurationError(
            f"SECRET_KEY is too short for the '{env}' environment "
            f"(minimum {MIN_SECRET_KEY_LENGTH} characters)."
        )
    # Secure Payment Links: when the feature is ON in a protected environment, the recoverable link
    # token must be sealed at rest — refuse to start without the encryption key rather than silently
    # fall back to storing tokens in plaintext. Validated here (startup), never at import, so the
    # test suite and local dev (feature off / unprotected env) are unaffected.
    if s.secure_links_enabled and not (s.SECURE_LINK_ENC_KEY or "").strip():
        raise InsecureConfigurationError(
            f"SECURE_LINKS_ENABLED is true in the '{env}' environment but SECURE_LINK_ENC_KEY is "
            "not set. Generate one with `python -c \"from cryptography.fernet import Fernet; "
            "print(Fernet.generate_key().decode())\"` and set it via the environment so recoverable "
            "link tokens are encrypted at rest."
        )
    if s.secure_links_enabled:
        from cryptography.fernet import Fernet
        try:
            Fernet((s.SECURE_LINK_ENC_KEY or "").strip().encode("utf-8"))
        except (ValueError, TypeError):
            # `from None`: the underlying error must not travel with a message about a secret.
            raise InsecureConfigurationError(
                f"SECURE_LINK_ENC_KEY is not a valid Fernet key in the '{env}' environment. It must "
                "be 32 url-safe base64-encoded bytes, as produced by Fernet.generate_key()."
            ) from None
        base_url = (s.SECURE_LINK_BASE_URL or "").strip()
        if not base_url:
            raise InsecureConfigurationError(
                f"SECURE_LINKS_ENABLED is true in the '{env}' environment but SECURE_LINK_BASE_URL "
                "is not set. Set it to the origin of the player portal (e.g. https://secure.example.com) "
                "so payment links can be shared."
            )
        if not base_url.startswith("https://") and env == "production":
            raise InsecureConfigurationError(
                f"SECURE_LINK_BASE_URL must use HTTPS in the '{env}' environment."
            )
