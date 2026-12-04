"""
Lightweight idempotent schema migration.

The project creates tables via ``Base.metadata.create_all`` (no Alembic).
``create_all`` never ALTERs existing tables or adds new values to existing
Postgres enums, so when new columns / enum values are introduced we reconcile
an already-seeded database here. Safe to run repeatedly and on a fresh DB
(every statement is ``IF NOT EXISTS`` / a no-op when already present).
"""
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

# (table, column, type) — added with ADD COLUMN IF NOT EXISTS.
_NEW_COLUMNS = [
    ("users", "created_at", "TIMESTAMP"),
    ("users", "merchant_role", "VARCHAR(32)"),
    ("users", "failed_attempts", "INTEGER DEFAULT 0 NOT NULL"),
    ("users", "locked_until", "TIMESTAMP"),
    ("users", "avatar", "TEXT"),
    ("users", "merchant_code", "VARCHAR(16)"),
    ("users", "whatsapp_enabled", "BOOLEAN DEFAULT TRUE NOT NULL"),
    ("users", "telegram_chat_id", "VARCHAR(32)"),   # Telegram notifications: recipient's chat id
    # Merchant-company onboarding: business country, settlement fee %, per-user personal name.
    ("users", "settlement_fee", "DOUBLE PRECISION"),
    ("users", "country", "VARCHAR(64)"),
    ("users", "full_name", "VARCHAR(128)"),
    # Support Management module: enrich SUPPORT_AGENT rows with member metadata + availability.
    ("users", "support_code", "VARCHAR(16)"),
    ("users", "support_department", "VARCHAR(64)"),
    ("users", "support_shift", "VARCHAR(24)"),
    ("users", "support_availability", "VARCHAR(16)"),
    ("users", "support_availability_at", "TIMESTAMP"),
    ("users", "support_archived", "BOOLEAN DEFAULT FALSE NOT NULL"),
    # Token revocation generation — see User.token_version. DEFAULT 0 is what makes the rollout
    # backward compatible: existing tokens carry no `ver` claim, are read as 0, and keep working.
    ("users", "token_version", "INTEGER DEFAULT 0 NOT NULL"),
    # Set on every successful login; shown as "Last Login" in the profile popup.
    ("users", "last_login_at", "TIMESTAMP"),
    # The member account's type and NEW/OLD standing as at THIS request — see Transaction.
    ("transactions", "sender_account_type", "VARCHAR(16)"),
    ("transactions", "account_profile", "VARCHAR(8)"),
    ("transactions", "merchant_ref", "VARCHAR(64)"),
    ("transactions", "admin_bank_details", "TEXT"),
    ("transactions", "admin_bank_image", "TEXT"),
    ("transactions", "admin_upi_id", "VARCHAR(64)"),
    # CARD deposits: the payment gateway link the Admin submits (Link Requested → Link Submitted).
    ("transactions", "payment_link", "VARCHAR(512)"),
    # Secure Payment Link delivery marker. NULL on every existing row, so nothing changes for them.
    ("transactions", "secure_delivery_at", "TIMESTAMP"),
    ("transactions", "utr", "VARCHAR(64)"),
    ("transactions", "notes", "TEXT"),
    ("transactions", "risk_analysis", "BOOLEAN DEFAULT FALSE NOT NULL"),
    ("transactions", "high_risk", "BOOLEAN DEFAULT FALSE NOT NULL"),
    ("transactions", "reject_reason", "TEXT"),
    ("transactions", "qr_expires_at", "TIMESTAMP"),
    ("transactions", "admin_utr", "VARCHAR(64)"),
    ("transactions", "payout_mode", "VARCHAR(24)"),
    ("transactions", "payout_details", "TEXT"),
    # Withdrawal payout accounting (Admin "Pay & Complete"): WHICH managed account was debited and
    # HOW it was paid. NULL on every historical row, which keeps the legacy member-map attribution
    # in place for them — nothing already completed changes value.
    ("transactions", "payout_account_ref", "VARCHAR(40)"),
    ("transactions", "payout_payment_method", "VARCHAR(16)"),
    ("transactions", "payout_manual_reference", "VARCHAR(64)"),
    ("transactions", "payout_remarks", "TEXT"),
    # Deposit type-specific fields (CASH / CRYPTO) stored as JSON.
    ("transactions", "deposit_details", "TEXT"),
    # Automatic deposit allocation: immutable snapshot of the receiving account actually sent
    # to the merchant. NULL on every manually-sent and historical row.
    ("transactions", "allocation_snapshot", "TEXT"),
    # Automatic withdrawal payout allocation: which transaction modes an account can PAY by, and
    # which leg of a (possibly split) payout a ledger entry settles. Both NULL on existing rows —
    # a NULL payout_modes means "every mode", so no account is disqualified by the migration, and
    # leg_no is backfilled to 1 for existing payout entries below.
    ("account_master", "payout_modes", "VARCHAR(64)"),
    ("account_ledger", "leg_no", "INTEGER"),
    # Highest Debit became a HARD DAILY LIMIT. These three preserve what the column used to mean
    # and record whether its current value was ever an Admin's deliberate choice.
    #  • observed_max_debit — the largest single debit ever seen leaving the account (the old
    #    high-water mark). Informational; nothing reads it to authorise a payout.
    #  • highest_debit_configured_at / _by — stamped when an Admin explicitly sets the limit.
    #    NULL means "never confirmed by a person", which is what the readiness report flags.
    ("account_master", "observed_max_debit", "DOUBLE PRECISION DEFAULT 0 NOT NULL"),
    ("account_master", "highest_debit_configured_at", "TIMESTAMP"),
    ("account_master", "highest_debit_configured_by", "VARCHAR(128)"),
    # 2026-09-23 — Highest Credit / Highest Debit are now PER-TRANSACTION caps, and the CUMULATIVE
    # daily ceilings moved into their own columns. Default 0 = "unconfigured" (never auto-selected),
    # exactly like the per-transaction fields; the backfill below seeds them behaviour-preservingly
    # from what highest_credit/highest_debit meant BEFORE the split (a daily ceiling), so no
    # account's live behaviour changes until an Admin sets a tighter per-transaction limit.
    ("account_master", "bank_daily_credit_limit", "DOUBLE PRECISION DEFAULT 0 NOT NULL"),
    ("account_master", "bank_daily_debit_limit", "DOUBLE PRECISION DEFAULT 0 NOT NULL"),
    # Payin Mode — which deposit types an account may receive. NULL on every existing row, and
    # NULL means "every mode", so adding it disqualifies no account (same rule as payout_modes).
    ("account_master", "payin_modes", "VARCHAR(96)"),
    # Reporting: approver / processor / creating-agent tracking.
    ("transactions", "approved_by", "VARCHAR(128)"),
    # WHO approved, as a person. supervisor_name / manager_name hold the merchant BUSINESS name,
    # so they cannot identify the individual; these can. Backfilled from remarks_history below.
    ("transactions", "approver_username", "VARCHAR(64)"),
    ("transactions", "approver_full_name", "VARCHAR(128)"),
    ("transactions", "processed_by", "VARCHAR(128)"),
    ("transactions", "agent_code", "VARCHAR(16)"),
    # Supervisor/Manager review-gate workflow: reviewer + admin actors/timestamps and
    # a JSON remarks history ({role,user,action,remark,at}).
    ("transactions", "remarks_history", "TEXT"),
    ("transactions", "supervisor_name", "VARCHAR(128)"),
    ("transactions", "supervisor_action_at", "TIMESTAMP"),
    ("transactions", "manager_name", "VARCHAR(128)"),
    ("transactions", "manager_action_at", "TIMESTAMP"),
    ("transactions", "admin_action_at", "TIMESTAMP"),
    # Merchant-chosen Authorized Approver ("Send To Approval" — demo only; NULL on Production).
    ("transactions", "approver_user_id", "INTEGER"),
    ("transactions", "approver_name", "VARCHAR(128)"),
    ("transactions", "approver_role", "VARCHAR(32)"),
    # Permanent creator snapshot (Merchant Username + Role at creation time).
    ("transactions", "creator_username", "VARCHAR(64)"),
    ("transactions", "creator_role", "VARCHAR(32)"),
    # Agent Management (Phase 4): Non-EPS agent + agent account assigned to a transaction.
    # Nullable; only ever written by the demo-gated agent-assignment endpoint (NULL in Production).
    ("transactions", "assigned_agent_id", "INTEGER"),
    ("transactions", "assigned_agent_account_id", "INTEGER"),
    ("transactions", "assigned_by", "VARCHAR(128)"),
    ("transactions", "assigned_by_id", "INTEGER"),
    ("transactions", "assigned_at", "TIMESTAMP"),
    # Audit: actor's business name (kept separate so `username` can hold the login username).
    ("audit_logs", "business", "VARCHAR(128)"),
    ("login_otps", "purpose", "VARCHAR(16) DEFAULT 'login' NOT NULL"),
    ("login_otps", "attempts", "INTEGER DEFAULT 0 NOT NULL"),
    ("merchant_bank_accounts", "member_id", "VARCHAR(64)"),
    ("merchant_bank_accounts", "upi_id", "VARCHAR(64)"),
    ("merchant_bank_accounts", "is_default", "BOOLEAN DEFAULT FALSE NOT NULL"),
    # Savings/Current for a member's saved sending account. Deliberately NULLABLE with no default
    # and no backfill: an existing row's real type is unknown, and inventing one would tell an
    # Admin something nobody ever said. NULL means "ask once", which is what the merchant form does.
    ("merchant_bank_accounts", "account_type", "VARCHAR(16)"),
    ("transactions", "sender_upi_id", "VARCHAR(64)"),
    ("transactions", "merchant_proofs", "TEXT"),
    # Admin payment receipts / settlement proofs as a JSON array — the multi-file counterpart of
    # the single `admin_proof`, which stays populated with the first file for older clients.
    ("transactions", "admin_proofs", "TEXT"),
    # Agent module: the multi-file counterpart of agent_transaction.slip_image, which stays
    # populated with the first file for older clients.
    ("agent_transaction", "slip_images", "TEXT"),
    # CDM deposits: the Admin's manual verification record (checklist + CDM/bank-credit references
    # + who confirmed the actual bank credit, and when). NULL on every non-CDM row.
    ("transactions", "cdm_verification", "TEXT"),
    # CDM deposits: what the merchant read off the machine's receipt when they uploaded it — the
    # ATM ID identifying the machine, and the transaction number it printed. Two different values
    # from two different lines of the same slip; neither is derived from the other or from the
    # request. NULL on every non-CDM row and on CDM rows raised before the fields existed.
    ("transactions", "cdm_atm_id", "VARCHAR(64)"),
    ("transactions", "cdm_txn_no", "VARCHAR(64)"),
    # The account's HARD DAILY limit for CDM deposits only — independent of highest_credit and
    # never derived from it. Defaults to 0, which means UNCONFIGURED (no CDM capacity), the same
    # convention the other two ceilings use. Additive: no existing row's behaviour changes until
    # an Admin sets a limit.
    ("account_master", "cdm_daily_limit", "DOUBLE PRECISION DEFAULT 0 NOT NULL"),
    # The IST date a deposit's receiving account was assigned — the date its daily credit usage
    # belongs to — and the once-only marker for the ACCOUNT_REQUESTED Admin alert. Both NULL on
    # existing rows; usage falls back to tx_date for NULL, so no historical figure changes.
    ("transactions", "account_assigned_on", "DATE"),
    ("transactions", "account_request_alerted_at", "TIMESTAMP"),
    # Cancellation reason capture (merchant cancels a pending request).
    ("transactions", "cancel_reason", "TEXT"),
    ("transactions", "cancelled_by", "VARCHAR(128)"),
    ("transactions", "cancelled_at", "TIMESTAMP"),
    ("admin_upis", "account_ref", "VARCHAR(40)"),
    ("audit_logs", "location", "VARCHAR(128)"),
    ("news", "priority", "VARCHAR(16) DEFAULT 'Normal' NOT NULL"),
    ("news", "publish_date", "DATE"),
    # News absorbs the Blog module: category + featured + view-count.
    ("news", "category", "VARCHAR(64) DEFAULT 'Announcements' NOT NULL"),
    ("news", "featured", "BOOLEAN DEFAULT FALSE NOT NULL"),
    ("news", "views", "INTEGER DEFAULT 0 NOT NULL"),
    # Blog simplified to News-style posts: plain category string + publish_date
    # (replaces the old slug/category_id/images/tags/engagement columns, which
    # stay as harmless orphans on already-deployed blog_posts tables).
    ("blog_posts", "category", "VARCHAR(64) DEFAULT 'Announcements' NOT NULL"),
    ("blog_posts", "publish_date", "DATE"),
    # Cyber Crime Complaint — case management (Phase 2).
    ("cyber_complaints", "priority", "VARCHAR(16) DEFAULT 'MEDIUM' NOT NULL"),
    ("cyber_complaints", "risk_level", "VARCHAR(16) DEFAULT 'LOW' NOT NULL"),
    ("cyber_complaints", "assigned_to", "VARCHAR(128)"),
    ("cyber_complaints", "assigned_to_id", "INTEGER"),
    ("cyber_complaints", "notes", "TEXT"),
    ("cyber_complaints", "resolution_notes", "TEXT"),
    ("cyber_complaints", "closed_at", "TIMESTAMP"),
    ("cyber_complaints", "opened_at", "TIMESTAMP"),
    ("cyber_complaints", "under_review_at", "TIMESTAMP"),
    ("cyber_complaints", "escalated_at", "TIMESTAMP"),
    ("cyber_complaints", "complaint_filed_at", "TIMESTAMP"),
    ("cyber_complaints", "stage_by", "TEXT"),
    # Support chat attachments (image/document sent by either party) — stored as a base64
    # data-URL in the row, mirroring transaction proofs. No separate file storage.
    ("support_messages", "attachment", "TEXT"),
    ("support_messages", "attachment_name", "VARCHAR(256)"),
    ("support_messages", "attachment_type", "VARCHAR(128)"),
    ("support_messages", "attachment_size", "INTEGER"),
    # KYC OCR: store the document type verified (passport/pan_card/aadhaar_card/…).
    ("kyc_verification_history", "document_type", "VARCHAR(32)"),
    # KYC: how the verification was performed (ID Number / Image Upload / DigiLocker).
    ("kyc_verification_history", "verification_method", "VARCHAR(16)"),
    # KYC name matching: confidence score (0-100, audit only) + derived status shown in the table.
    ("kyc_verification_history", "match_score", "INTEGER"),
    ("kyc_verification_history", "match_status", "VARCHAR(24)"),
    # Account Management high-water marks: highest single Deposit credited to the account, and
    # highest single Debit (withdrawal/settlement) processed from it. highest_debit replaces the
    # former lowest_credit (dropped below in ensure_schema).
    ("account_master", "highest_credit", "DOUBLE PRECISION DEFAULT 0 NOT NULL"),
    ("account_master", "highest_debit", "DOUBLE PRECISION DEFAULT 0 NOT NULL"),
    # Fixed "Highest Debit" value the admin sets at creation; when >0 a completed debit BELOW it
    # raises a low-debit alert. Default 0 (no alert). Existing accounts keep 0 → no backfill.
    ("account_master", "debit_alert_threshold", "DOUBLE PRECISION DEFAULT 0 NOT NULL"),
    # Automatic deposit allocation: the Admin's "Own Account" classification. DEFAULT FALSE so
    # every existing account keeps behaving exactly as it does today until an Admin sets it.
    ("account_master", "is_own_account", "BOOLEAN DEFAULT FALSE NOT NULL"),
    # ── Isolated Agent Transaction subsystem: the deposit chain that mirrors the merchant
    # workflow (Account Request → Account Submitted → Slip → Supervisor Approval → Mark Deposit).
    # All additive & nullable, so existing agent rows are untouched.
    ("agent_transaction", "txn_method", "VARCHAR(16)"),
    ("agent_transaction", "sender_upi_id", "VARCHAR(64)"),
    ("agent_transaction", "sender_account_holder", "VARCHAR(128)"),
    ("agent_transaction", "sender_account_number", "VARCHAR(64)"),
    ("agent_transaction", "sender_ifsc", "VARCHAR(24)"),
    ("agent_transaction", "sender_bank_name", "VARCHAR(128)"),
    ("agent_transaction", "sender_branch", "VARCHAR(128)"),
    ("agent_transaction", "agent_account_id", "INTEGER"),
    ("agent_transaction", "agent_account_ref", "VARCHAR(16)"),
    ("agent_transaction", "agent_account_type", "VARCHAR(16)"),
    ("agent_transaction", "agent_account_detail", "TEXT"),
    ("agent_transaction", "account_submitted_by", "VARCHAR(128)"),
    ("agent_transaction", "account_submitted_at", "TIMESTAMP"),
    ("agent_transaction", "slip_image", "TEXT"),
    ("agent_transaction", "slip_submitted_by", "VARCHAR(128)"),
    ("agent_transaction", "slip_submitted_at", "TIMESTAMP"),
    ("agent_transaction", "supervisor_name", "VARCHAR(128)"),
    ("agent_transaction", "supervisor_action_at", "TIMESTAMP"),
    ("agent_transaction", "manager_name", "VARCHAR(128)"),
    ("agent_transaction", "manager_action_at", "TIMESTAMP"),
    ("agent_transaction", "review_remark", "TEXT"),
    ("agent_transaction", "deposited_by", "VARCHAR(128)"),
    ("agent_transaction", "deposited_at", "TIMESTAMP"),
    ("agent_transaction", "deposit_utr", "VARCHAR(64)"),
    ("agent_transaction", "deposit_proof", "TEXT"),
    ("agent_transaction", "approver_role", "VARCHAR(32)"),
    # Withdrawal chain: the member account the payout is sent to (agent_member_bank_account is a
    # NEW table, so create_all makes it — only these ALTERs are needed here).
    ("agent_transaction", "payout_account_id", "INTEGER"),
    ("agent_transaction", "payout_account_holder", "VARCHAR(128)"),
    ("agent_transaction", "payout_account_number", "VARCHAR(32)"),
    ("agent_transaction", "payout_ifsc", "VARCHAR(16)"),
    ("agent_transaction", "payout_bank_name", "VARCHAR(128)"),
    ("agent_transaction", "payout_branch", "VARCHAR(128)"),
    ("agent_transaction", "payout_upi_id", "VARCHAR(64)"),
    # Aadhaar cardholder photo, captured at verification time (the provider's xml_file URL is
    # presigned and expires after 48h, so it cannot be re-fetched later).
    ("kyc_verification_history", "aadhaar_photo", "TEXT"),
    # Country/dial code for the agent-module phone fields (national number stays in `mobile`).
    ("agent_master", "mobile_code", "VARCHAR(8)"),
    ("agent_transaction", "mobile_code", "VARCHAR(8)"),
    # Cash/Crypto deposit: what Submit Account captures instead of an Agent Account.
    ("agent_transaction", "wallet_address", "VARCHAR(128)"),
    ("agent_transaction", "account_proof", "TEXT"),
    # Per-leg agent fees, replacing the single fees_pct: a deposit charges pay_in_fee, a withdrawal
    # pay_out_fee, a settlement settlement_fee. Deliberately NO column default — they land NULL so
    # the backfill below can seed them from fees_pct and existing agents keep the commission they
    # had before the split. A DEFAULT 0 here would silently zero every existing agent's fee.
    ("agent_master", "pay_in_fee", "DOUBLE PRECISION"),
    ("agent_master", "pay_out_fee", "DOUBLE PRECISION"),
    ("agent_master", "settlement_fee", "DOUBLE PRECISION"),
    # When the agent transaction actually completed. Each completion route previously recorded
    # only its own step timestamp, so "Completed Date & Time" had to guess; this is the one
    # authoritative value. Backfilled from the audit trail below.
    ("agent_transaction", "completed_at", "TIMESTAMP"),
    # Member-supplied Reference Number, captured on the Create Agent Withdrawal Request form next
    # to the Unique Note Number. Not unique (unlike note_number) — it is the member's reference.
    ("agent_transaction", "member_reference", "VARCHAR(64)"),
    # Per-leg reference-code prefixes configured on the agent (DEP / WIT / SET). Seeded below for
    # agents that predate them.
    ("agent_master", "deposit_code", "VARCHAR(3)"),
    ("agent_master", "withdrawal_code", "VARCHAR(3)"),
    ("agent_master", "settlement_code", "VARCHAR(3)"),
]

# ── BI / reporting read-only views ───────────────────────────────────────────
# (name, SELECT body) — created with CREATE OR REPLACE VIEW, which is naturally idempotent
# (no IF NOT EXISTS needed). These exist SOLELY for external consumption (BI tools, analyst
# SQL access, finance/compliance exports) — the application itself never queries them; every
# existing API route keeps reading the base tables exactly as before. See
# docs / the "PostgreSQL Views" plan for why this list is deliberately short: a repo-wide
# audit found no SQL-join duplication anywhere in this codebase (every model denormalizes
# what a join would fetch, directly onto the row, at write time), so a broad view layer would
# not consolidate anything real. These four cover the genuine reporting/compliance/audit-
# export use cases and nothing else.
_VIEWS = [
    # One row per transaction (Deposit/Withdrawal/Settlement — one table, differentiated by
    # `type`). Excludes every base64 proof/image column (mirrors the existing deferred=True
    # precedent on those same columns in models.py) and the internal JSON blob columns
    # (deposit_details/payout_details/remarks_history). account_number is masked to its last
    # 4 digits rather than dropped — enough for reconciliation without exporting full
    # account numbers to a general-access BI view.
    ("vw_transaction_report", """
        SELECT
            t.id,
            t.ref,
            t.type::text AS transaction_type,
            t.status::text AS status,
            t.amount,
            t.merchant_name AS merchant_business,
            t.member_name,
            t.member_id,
            t.deposit_type,
            t.payout_mode,
            t.bank_name,
            t.account_holder,
            t.ifsc,
            CASE WHEN t.account_number IS NOT NULL AND length(t.account_number) >= 4
                 THEN '****' || RIGHT(t.account_number, 4)
                 ELSE t.account_number END AS account_number_masked,
            t.utr,
            t.approved_by,
            t.processed_by,
            t.supervisor_name,
            t.manager_name,
            t.high_risk,
            t.risk_analysis,
            t.reject_reason,
            t.cancel_reason,
            t.creator_username,
            t.creator_role,
            t.tx_date,
            t.tx_time,
            t.created_at
        FROM transactions t
    """),
    # One row per merchant BUSINESS (not per staff login). merchant_role IS NULL is the
    # canonical company/business row created once at onboarding (see create_merchant in
    # users.py) — every staff login (DEO/Supervisor/Manager/…) is a separate User row with
    # merchant_role set, sharing the same business `name`. The aggregate joins through ALL
    # User ids sharing that name (mirrors compute_balance's own "aggregated across all
    # merchant users sharing a business name"). The completed-status filters below are
    # copied verbatim from compute_balance/compute_global_summary in transactions.py
    # (_COMPLETED_STATUSES = {COMPLETED, DEPOSITED} for deposits; COMPLETED only for
    # withdrawals/settlements) — keep these two in sync if that definition ever changes,
    # or this view's totals will silently disagree with the app's own dashboard.
    ("vw_merchant_report", """
        SELECT
            m.merchant_code,
            m.name AS business_name,
            m.full_name AS owner_name,
            m.email,
            m.phone,
            m.country,
            m.pay_in_fee,
            m.pay_out_fee,
            m.settlement_fee,
            m.risk::text AS risk,
            m.active,
            m.created_at,
            m.last_login_at,
            COALESCE(agg.total_deposits, 0) AS total_deposits,
            COALESCE(agg.total_withdrawals, 0) AS total_withdrawals,
            COALESCE(agg.total_settlements, 0) AS total_settlements,
            COALESCE(agg.total_deposits, 0) - COALESCE(agg.total_withdrawals, 0)
                - COALESCE(agg.total_settlements, 0) AS total_available_balance,
            COALESCE(agg.deposit_count, 0) AS deposit_count,
            COALESCE(agg.withdrawal_count, 0) AS withdrawal_count,
            COALESCE(agg.settlement_count, 0) AS settlement_count
        FROM users m
        LEFT JOIN (
            SELECT
                u2.name AS business_name,
                SUM(CASE WHEN t.type::text IN ('DEPOSIT','DEPOSIT_REQUEST')
                          AND t.status::text IN ('COMPLETED','DEPOSITED')
                         THEN t.amount ELSE 0 END) AS total_deposits,
                SUM(CASE WHEN t.type::text IN ('WITHDRAWAL','WITHDRAWAL_REQUEST')
                          AND t.status::text = 'COMPLETED'
                         THEN t.amount ELSE 0 END) AS total_withdrawals,
                SUM(CASE WHEN t.type::text IN ('SETTLEMENT','SETTLEMENT_REQUEST')
                          AND t.status::text = 'COMPLETED'
                         THEN t.amount ELSE 0 END) AS total_settlements,
                COUNT(CASE WHEN t.type::text IN ('DEPOSIT','DEPOSIT_REQUEST') THEN 1 END) AS deposit_count,
                COUNT(CASE WHEN t.type::text IN ('WITHDRAWAL','WITHDRAWAL_REQUEST') THEN 1 END) AS withdrawal_count,
                COUNT(CASE WHEN t.type::text IN ('SETTLEMENT','SETTLEMENT_REQUEST') THEN 1 END) AS settlement_count
            FROM transactions t
            JOIN users u2 ON u2.id = t.merchant_id
            WHERE u2.role::text = 'MERCHANT'
            GROUP BY u2.name
        ) agg ON agg.business_name = m.name
        WHERE m.role::text = 'MERCHANT' AND m.merchant_role IS NULL
    """),
    # Compliance/audit export. HARD EXCLUSION (not a style choice): request_json,
    # response_json and aadhaar_photo carry raw government-ID numbers, full provider
    # payloads and an actual photo of the person — never expose these to a general-access
    # BI view. generated_link (a live DigiLocker URL) is excluded as irrelevant to reporting.
    # Mirrors the same summary shape the app's own _history_summary() already exposes.
    ("vw_kyc_history", """
        SELECT
            id,
            membership_id,
            member_name,
            verification_type,
            verification_method,
            reference_id,
            document_type,
            transaction_id,
            verification_status,
            match_score,
            match_status,
            error_message,
            merchant_business,
            created_by,
            created_at,
            updated_at
        FROM kyc_verification_history
    """),
    # Stable external read surface over audit_logs. The table is already flat/denormalized
    # (username/role/business are already on the row — no join needed), so this view adds no
    # new consolidation; its value is a stable contract external tools can query against
    # without depending on the raw table's internal structure.
    ("vw_audit_logs", """
        SELECT
            id,
            username,
            role,
            business,
            action_type,
            entity_type,
            entity_id,
            old_value,
            new_value,
            reason,
            ip_address,
            location,
            created_at
        FROM audit_logs
    """),
]

# ── Performance indexes ──────────────────────────────────────────────────────
# (name, table, columns-expression) — created with CREATE INDEX CONCURRENTLY IF NOT
# EXISTS so building them never takes an ACCESS EXCLUSIVE lock (writes keep flowing)
# even on a multi-million-row transactions table. These back the server-side paginated
# list endpoints (ordering + WHERE filters run in Postgres, not in Python): every list
# query orders by created_at and filters on some combination of merchant_id / status /
# type / member_id / assigned_agent_id, and /mine is (merchant_id, created_at).
# create_all builds the tables first; these only add indexes, never touch data.
_NEW_INDEXES = [
    # transactions — the merchant/admin/overseer feeds.
    ("ix_txn_created_at",            "transactions",     "(created_at DESC)"),
    ("ix_txn_merchant_created",      "transactions",     "(merchant_id, created_at DESC)"),
    ("ix_txn_status",                "transactions",     "(status)"),
    ("ix_txn_type",                  "transactions",     "(type)"),
    ("ix_txn_member_id",             "transactions",     "(member_id)"),
    ("ix_txn_assigned_agent_id",     "transactions",     "(assigned_agent_id)"),
    ("ix_txn_approver_user_id",      "transactions",     "(approver_user_id)"),
    # agent_transaction — the isolated Agent Portal ledger (always business-scoped).
    ("ix_agenttxn_business_id",      "agent_transaction", "(merchant_business, id DESC)"),
    ("ix_agenttxn_created_at",       "agent_transaction", "(created_at DESC)"),
    ("ix_agenttxn_status",           "agent_transaction", "(status)"),
    ("ix_agenttxn_type",             "agent_transaction", "(txn_type)"),
    ("ix_agenttxn_membership_id",    "agent_transaction", "(membership_id)"),
    ("ix_agenttxn_agent_master_id",  "agent_transaction", "(agent_master_id)"),
    # account_ledger — the managed-account accounting ledger (per-account statement + balance).
    ("ix_acctledger_account_created", "account_ledger",   "(account_ref, created_at DESC)"),
    ("ix_acctledger_txn_ref",         "account_ledger",   "(transaction_ref)"),
    # Withdrawal payout attribution: the balance/statement views filter completed debits by the
    # account they were actually paid from.
    ("ix_txn_payout_account_ref",     "transactions",     "(payout_account_ref)"),
    # One live Secure Payment Link per deposit.
    ("uq_secure_session_live",        "secure_payment_session",
     "(transaction_id) WHERE status IN ('ACTIVE','PROOF_SUBMITTED')", True),
    # Automatic deposit allocation. The engine's hot path is "today's credit used per account",
    # which filters deposits by (admin_ref, tx_date) — this is the index that keeps that a lookup
    # rather than a scan as the transaction table grows.
    ("ix_txn_admin_ref_date",         "transactions",     "(admin_ref, tx_date)"),
    # deposit_allocation — the allocation audit journal (per-deposit lookup + per-account history).
    ("ix_depalloc_txn_ref",           "deposit_allocation", "(transaction_ref)"),
    ("ix_depalloc_account_created",   "deposit_allocation", "(account_ref, created_at DESC)"),
    # withdrawal_payout_leg — the payout allocation. The engine's hot path is "today's debit used
    # per account", which filters live legs by (account_ref, leg_date); the per-withdrawal lookup
    # reads them by transaction_ref.
    ("ix_wdleg_account_date",         "withdrawal_payout_leg", "(account_ref, leg_date)"),
    ("ix_wdleg_txn_ref",              "withdrawal_payout_leg", "(transaction_ref)"),
    ("ix_wdleg_status",               "withdrawal_payout_leg", "(status)"),
    # At most ONE LIVE leg per (withdrawal, account). Partial by design: RELEASED legs are history
    # and a withdrawal can legitimately hold several against one account (allocated, returned,
    # re-allocated, returned again), so a constraint spanning every status would break
    # re-allocation. A double debit is blocked separately, by the ledger's own uniqueness.
    ("uq_wd_leg_live",                "withdrawal_payout_leg",
     "(transaction_ref, account_ref) WHERE status = 'ALLOCATED'", True),
    # withdrawal_allocation — the payout allocation journal.
    ("ix_wdalloc_txn_ref",            "withdrawal_allocation", "(transaction_ref)"),
    ("ix_wdalloc_account_created",    "withdrawal_allocation", "(account_ref, created_at DESC)"),
]

# New enum values keyed by an existing label that lives in the same enum type
# (used to discover the actual Postgres type name regardless of how it's named).
_NEW_ENUM_VALUES = [
    ("ACCOUNT_REQUESTED", "SLIP_SUBMITTED"),  # txstatus
    ("LOW", "CRITICAL"),                       # risklevel
    # Supervisor/Manager review-gate workflow statuses (txstatus).
    ("COMPLETED", "PENDING_APPROVAL"),
    ("COMPLETED", "SUPERVISOR_REVIEW"),
    ("COMPLETED", "MANAGER_REVIEW"),
    ("COMPLETED", "RESUBMITTED"),
    ("COMPLETED", "DEPOSITED"),
    # Automatic deposit allocation: the exception state for a request no account was eligible for.
    ("COMPLETED", "NO_ELIGIBLE_ACCOUNT"),
]


async def _widen_column(conn, table: str, column: str, length: int) -> None:
    """Widen a VARCHAR column — but only when it is not already at least that wide.

    Postgres refuses ALTER COLUMN TYPE on a column any view depends on, and the BI views in
    ``_VIEWS`` are (re)created at the end of every startup. Creating them last is enough on a
    database that has never had them; it is NOT enough from the SECOND startup onward, where the
    column already carries its target type but the view now exists and depends on it — the
    unconditional ALTER then aborts the whole ensure_schema transaction and the app never starts
    (observed on Demo: `cannot alter type of a column used by a view or rule … rule _RETURN on
    view vw_merchant_report depends on column "merchant_role"`).

    Checking the current width first makes the statement a no-op on an already-migrated database,
    while a fresh one still performs the widening before any view exists. Never narrows a column.
    """
    current = (await conn.execute(text(
        "SELECT character_maximum_length FROM information_schema.columns "
        "WHERE table_schema = current_schema() AND table_name = :t AND column_name = :c"
    ), {"t": table, "c": column})).scalar()
    if current is not None and current < length:
        await conn.execute(text(f"ALTER TABLE {table} ALTER COLUMN {column} TYPE VARCHAR({length})"))


async def ensure_schema(engine: AsyncEngine) -> None:
    # ── Columns + backfill (safe inside a transaction) ──
    async with engine.begin() as conn:
        for table, column, coltype in _NEW_COLUMNS:
            await conn.execute(
                text(f'ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {column} {coltype}')
            )
        # Independent per-type transaction-reference sequences (DEP/WIT/SET → DEP000001 …).
        # Created once; each is reset to 1 when transaction data is cleared. START WITH 1 so a
        # fresh database's first transaction of each type is …000001.
        for seq in ("deposit_ref_seq", "withdrawal_ref_seq", "settlement_ref_seq"):
            await conn.execute(text(f"CREATE SEQUENCE IF NOT EXISTS {seq} START WITH 1"))
        # Account ledger entry references (ADJ000001 / LED000001). Its OWN sequence, in its own
        # namespace: no existing DEP/WIT/SET transaction reference is read, reused or renumbered.
        await conn.execute(text("CREATE SEQUENCE IF NOT EXISTS account_ledger_ref_seq START WITH 1"))
        # ── Withdrawal payout legs: the ledger's double-debit guard widens to cover a SPLIT ──
        # A withdrawal paid from several accounts posts one entry per account, so uniqueness moves
        # from (entry_type, transaction_ref) to (entry_type, transaction_ref, leg_no). Existing
        # payout entries are backfilled to leg 1 FIRST: Postgres treats NULLs in a UNIQUE index as
        # distinct, so leaving them NULL would silently weaken the guarantee that a withdrawal
        # cannot be debited twice. Manual adjustments have no transaction_ref and stay NULL, which
        # is what lets an account hold any number of them.
        await conn.execute(text(
            "UPDATE account_ledger SET leg_no = 1 "
            "WHERE leg_no IS NULL AND transaction_ref IS NOT NULL"
        ))
        await conn.execute(text(
            "ALTER TABLE account_ledger DROP CONSTRAINT IF EXISTS uq_account_ledger_txn"))
        await conn.execute(text(
            "DO $$ BEGIN "
            "  ALTER TABLE account_ledger ADD CONSTRAINT uq_account_ledger_txn_leg "
            "    UNIQUE (entry_type, transaction_ref, leg_no); "
            "EXCEPTION WHEN duplicate_table OR duplicate_object THEN NULL; END $$;"
        ))
        # Backfill created_at from the legacy created date for existing rows.
        await conn.execute(
            text("UPDATE users SET created_at = created::timestamp WHERE created_at IS NULL")
        )
        # Agents created before the fee split carry a single fees_pct. Seed all three per-leg fees
        # from it so their commission is unchanged by the split; only rows never touched by the new
        # form are affected (NULL), so re-running this can never overwrite a real edit.
        await conn.execute(text(
            "UPDATE agent_master SET pay_in_fee = COALESCE(pay_in_fee, fees_pct), "
            "pay_out_fee = COALESCE(pay_out_fee, fees_pct), "
            "settlement_fee = COALESCE(settlement_fee, fees_pct) "
            "WHERE pay_in_fee IS NULL OR pay_out_fee IS NULL OR settlement_fee IS NULL"
        ))
        # Agents created before the per-leg reference codes existed have none. Seed them with the
        # legacy prefixes their transactions already use (AGD/AGW/AGS) rather than a new value, so
        # their reference numbering continues from where it is instead of restarting at 000001 and
        # colliding with rows they already own. Only NULLs are touched, so this can never overwrite
        # a code an operator configured, and re-running it is a no-op.
        await conn.execute(text(
            "UPDATE agent_master SET deposit_code = COALESCE(deposit_code, 'AGD'), "
            "withdrawal_code = COALESCE(withdrawal_code, 'AGW'), "
            "settlement_code = COALESCE(settlement_code, 'AGS') "
            "WHERE deposit_code IS NULL OR withdrawal_code IS NULL OR settlement_code IS NULL"
        ))
        # Backfill completed_at for agent transactions that finished before the column existed.
        # agent_transaction_audit records every workflow step with its exact timestamp, so the
        # LATEST completing action on a row IS the moment it completed — this recovers the true
        # value rather than approximating it. MANAGER_APPROVED counts because a BANK/UPI withdrawal
        # completes at the Manager gate; for a CASH/CRYPTO withdrawal a later COMPLETED entry
        # exists and MAX() correctly prefers it. The COALESCE tail covers rows whose audit history
        # predates the action names, degrading to the step timestamp each route did record.
        # Scoped to already-completed rows and to completed_at IS NULL, so it is idempotent and can
        # never overwrite a value written by the application.
        await conn.execute(text(
            "UPDATE agent_transaction t SET completed_at = COALESCE("
            "  (SELECT MAX(a.created_at) FROM agent_transaction_audit a"
            "     WHERE a.agent_transaction_id = t.id"
            "       AND a.action IN ('DEPOSITED', 'COMPLETED', 'APPROVED', 'MANAGER_APPROVED')),"
            "  t.deposited_at, t.approved_at, t.manager_action_at, t.updated_at, t.created_at) "
            "WHERE t.completed_at IS NULL "
            "  AND t.status IN ('APPROVED', 'DEPOSITED', 'COMPLETED')"
        ))
        # created_by used to record the actor's NAME, but every merchant user shares the business
        # name (e.g. "BELLAGIO"), so it identified nobody. It records the username now; repoint the
        # existing rows via created_by_id, which is the exact author — no guessing from the name.
        for _tbl in ("agent_master", "agent_account"):
            await conn.execute(text(
                f"UPDATE {_tbl} t SET created_by = u.username FROM users u "
                f"WHERE t.created_by_id = u.id AND t.created_by IS DISTINCT FROM u.username"
            ))
        # Widen merchant_role for the longer operator roles (e.g. WITHDRAWAL_OPERATOR).
        await _widen_column(conn, "users", "merchant_role", 32)
        # The isolated agent ledger now carries the merchant workflow's status labels, and the
        # longest (ACCOUNT_REQUESTED / ACCOUNT_SUBMITTED / SUPERVISOR_REVIEW = 17 chars) overflow
        # the original VARCHAR(16). Widening is lossless and idempotent.
        await _widen_column(conn, "agent_transaction", "status", 24)
        # The agent audit trail's longest action, PAYMENT_DETAILS_SUBMITTED, is 25 characters and
        # overflowed the original VARCHAR(24): every Pay and Upload Slip insert failed with
        # StringDataRightTruncation, aborting the transaction, so no agent withdrawal of any method
        # could record its payment or be completed. Widening is lossless and idempotent.
        await _widen_column(conn, "agent_transaction_audit", "action", 32)
        # A CASH/CRYPTO deposit has no Token Details / Note Number at creation — they are captured
        # at Submit Account — so these two can no longer be NOT NULL. Existing rows keep their
        # values; only the constraint is relaxed.
        for col in ("token_details", "note_number"):
            await conn.execute(text(f"ALTER TABLE agent_transaction ALTER COLUMN {col} DROP NOT NULL"))
        # Saved member records can now hold a UPI without a full bank account → relax NOT NULL.
        for col in ("account_holder", "account_number", "ifsc", "branch"):
            await conn.execute(text(f"ALTER TABLE merchant_bank_accounts ALTER COLUMN {col} DROP NOT NULL"))
        # Backfill serial Merchant IDs (MID000001…) for existing merchants missing one,
        # continuing after the highest code already assigned (idempotent / collision-safe).
        await conn.execute(text(
            "WITH base AS ("
            "  SELECT COALESCE(MAX(CAST(SUBSTRING(merchant_code FROM 4) AS INTEGER)), 0) AS maxn"
            "  FROM users WHERE merchant_code ~ '^MID[0-9]+$'"
            "), numbered AS ("
            "  SELECT id, ROW_NUMBER() OVER (ORDER BY id) AS rn"
            "  FROM users WHERE role::text = 'MERCHANT' AND merchant_code IS NULL"
            ") "
            "UPDATE users SET merchant_code = 'MID' || LPAD((numbered.rn + base.maxn)::text, 6, '0') "
            "FROM numbered, base WHERE users.id = numbered.id"
        ))
        # ── Blog → News merge: copy existing blog posts into the News module (one content
        # module now). Idempotent: skips any blog title already present in news, so repeated
        # startups never duplicate. Maps category/cover image/published/publish_date across.
        await conn.execute(text(
            "INSERT INTO news (section, category, title, body, image, author_name, "
            "  published, featured, views, priority, publish_date, created_at) "
            "SELECT 'Announcements', COALESCE(b.category, 'Announcements'), b.title, "
            "  COALESCE(NULLIF(b.content, ''), b.short_description, ''), b.cover_image, "
            "  COALESCE(b.author_name, 'Super Admin'), (b.status = 'PUBLISHED'), FALSE, 0, "
            "  'Normal', b.publish_date, COALESCE(b.created_at, NOW()) "
            "FROM blog_posts b "
            "WHERE NOT EXISTS (SELECT 1 FROM news n WHERE n.title = b.title)"
        ))
        # Support Management: back-fill merchant assignments for LEGACY support agents only
        # (those never onboarded through the module → support_code IS NULL) that have no
        # assignments yet, so they keep their pre-feature "see all merchants" access. New members
        # created through the module always have a support_code and explicit assignments, so they
        # are never touched here. Idempotent: once an agent has any assignment it is skipped.
        await conn.execute(text(
            "INSERT INTO support_assignments (support_id, merchant_id, assigned_at) "
            "SELECT s.id, m.id, NOW() FROM users s CROSS JOIN users m "
            "WHERE s.role::text = 'SUPPORT_AGENT' AND s.support_code IS NULL "
            "AND m.role::text = 'MERCHANT' "
            "AND NOT EXISTS (SELECT 1 FROM support_assignments a WHERE a.support_id = s.id)"
        ))
        # Settlements are now created by the Supervisor and go straight to the Admin (no review
        # gate). Move any in-flight settlement still sitting in a Supervisor/Manager review queue
        # to the Admin queue (SLIP_SUBMITTED) so it stays actionable. Idempotent once drained.
        await conn.execute(text(
            "UPDATE transactions SET status = 'SLIP_SUBMITTED' "
            "WHERE status::text IN ('SUPERVISOR_REVIEW', 'MANAGER_REVIEW') AND type::text LIKE 'SETTLEMENT%'"
        ))
        # Seed each account's Highest Credit from its existing completed deposits, so an account
        # deployed before the limit existed starts with a workable value instead of 0. Only touches
        # accounts still at the 0 default → never overwrites an admin-configured value, and is a
        # no-op on every subsequent startup (the value is non-zero by then).
        #
        # Highest Credit is now the account's HARD DAILY CREDIT LIMIT (services/deposit_allocation),
        # and an account at 0 has no capacity and is never allocated a deposit. Seeding it from the
        # largest single deposit the account has actually taken is therefore the conservative
        # starting point — a ceiling the account is known to have handled — and an Admin sets the
        # real figure from Account Management → the account's Details popup.
        await conn.execute(text(
            "UPDATE account_master a SET highest_credit = s.hi "
            "FROM ("
            "  SELECT admin_ref, MAX(amount) AS hi FROM transactions "
            "  WHERE type::text LIKE 'DEPOSIT%' AND status::text IN ('COMPLETED','DEPOSITED') "
            "    AND admin_ref IS NOT NULL GROUP BY admin_ref"
            ") s "
            "WHERE a.reference_number = s.admin_ref AND a.highest_credit = 0"
        ))
        # Highest Debit is a HARD DAILY LIMIT and it is NEVER inferred from history.
        #
        # This block used to seed it with MAX(single debit) for any account still at 0. Under the
        # old high-water semantics that was the right value; as a DAILY ceiling it is systematically
        # WRONG — an account that legitimately makes ten ₹50,000 payouts a day would be given a
        # ₹50,000 daily limit and stop after the first one. A limit nobody chose is not a policy,
        # and guessing one silently is worse than having none, so nothing is written to
        # `highest_debit` here any more.
        #
        # The figure itself is not lost: it is preserved in `observed_max_debit`, where an Admin
        # can see what the account has actually handled while choosing a real daily limit. Existing
        # `highest_debit` values are also left untouched — this migration never edits a limit — and
        # those never confirmed by an Admin are reported by
        # GET /api/accounts/debit-limit-readiness. Idempotent: it only ever raises the observed
        # maximum, so re-running cannot lower it.
        await conn.execute(text(
            "UPDATE account_master a SET observed_max_debit = s.hi "
            "FROM ("
            "  SELECT ma.reference_number AS ref, MAX(t.amount) AS hi "
            "  FROM transactions t "
            "  JOIN ("
            "    SELECT DISTINCT ON (member_id) member_id, reference_number "
            "    FROM account_transaction WHERE member_id IS NOT NULL "
            "    ORDER BY member_id, id DESC"
            "  ) ma ON ma.member_id = t.member_id "
            "  WHERE (t.type::text LIKE 'WITHDRAWAL%' OR t.type::text LIKE 'SETTLEMENT%') "
            "    AND t.status::text = 'COMPLETED' "
            "  GROUP BY ma.reference_number"
            ") s "
            "WHERE a.reference_number = s.ref AND COALESCE(a.observed_max_debit, 0) < s.hi"
        ))
        # Carry the pre-existing high-water value across too. Before this change `highest_debit`
        # WAS the largest single debit, so on an already-deployed database it is the better record
        # of what the account has handled. Only ever raises the observed maximum.
        await conn.execute(text(
            "UPDATE account_master SET observed_max_debit = highest_debit "
            "WHERE COALESCE(observed_max_debit, 0) < COALESCE(highest_debit, 0)"
        ))
        # Backfill the approving PERSON from the review history, which has recorded the actor's
        # username on every entry since the review gate existed. Without this, every historical row
        # shows a role with no name — the data is already there, it was just never promoted to a
        # column. Only fills rows that have none, so it is idempotent.
        #
        # `remarks_history` is TEXT holding JSON and a malformed value would abort the whole
        # migration on the cast, so each row is validated first. DISTINCT ON keeps the LAST
        # approval when a row was approved more than once.
        await conn.execute(text(
            "UPDATE transactions t SET approver_username = s.username "
            "FROM ("
            "  SELECT DISTINCT ON (t2.id) t2.id AS id, e->>'username' AS username "
            "  FROM transactions t2, "
            "       LATERAL jsonb_array_elements(t2.remarks_history::jsonb) AS e "
            "  WHERE t2.remarks_history IS NOT NULL "
            "    AND pg_input_is_valid(t2.remarks_history, 'jsonb') "
            "    AND e->>'action' = 'APPROVED' "
            "    AND COALESCE(e->>'username', '') <> '' "
            "    AND upper(COALESCE(e->>'role', '')) "
            "        NOT IN ('ADMIN', 'SUPER_ADMIN', 'SUPERADMIN', 'SUPPORT') "
            "  ORDER BY t2.id, e->>'at' DESC"
            ") s "
            "WHERE t.id = s.id AND COALESCE(t.approver_username, '') = ''"
        ))
        # ── 2026-09-23: split the daily ceiling out of Highest Credit / Highest Debit ──
        # Before this, `highest_credit` / `highest_debit` WERE the cumulative daily ceilings the
        # engines enforced. They are now PER-TRANSACTION caps, and the daily ceiling lives in
        # `bank_daily_credit_limit` / `bank_daily_debit_limit`. To change no account's behaviour on
        # deploy, seed the new daily column from the value the old column already held — so daily =
        # per-transaction initially, which reproduces the previous single-ceiling arithmetic exactly
        # (a single txn was already bounded by the daily figure under the old cumulative test).
        #
        # Only rows still at the 0 default are touched, so this never overwrites an Admin's later
        # choice and is a no-op on every subsequent startup. An Admin then lowers the per-transaction
        # Highest Credit/Debit in Account Management while the daily ceiling stays where it was.
        await conn.execute(text(
            "UPDATE account_master SET bank_daily_credit_limit = highest_credit "
            "WHERE COALESCE(bank_daily_credit_limit, 0) = 0 AND COALESCE(highest_credit, 0) > 0"
        ))
        await conn.execute(text(
            "UPDATE account_master SET bank_daily_debit_limit = highest_debit "
            "WHERE COALESCE(bank_daily_debit_limit, 0) = 0 AND COALESCE(highest_debit, 0) > 0"
        ))
        # ── 2026-09-23: NO_ELIGIBLE_ACCOUNT is retired as a workflow status ──
        # A request automation could not place now waits in ACCOUNT_REQUESTED, the Admin's existing
        # manual queue (the reason stays on the allocation journal). Any row still parked in the old
        # exception state is moved there, so it can be worked by hand whatever the Automation switch
        # says — the old state's only exit was a Retry that refuses while automation is OFF, which
        # stranded real withdrawals. Compared as text so this is a no-op (not an error) on a
        # database whose enum never had the value. Idempotent: nothing matches on later startups.
        await conn.execute(text(
            "UPDATE transactions SET status = 'ACCOUNT_REQUESTED' "
            "WHERE status::text = 'NO_ELIGIBLE_ACCOUNT'"
        ))
        # The former Lowest Credit column is superseded by Highest Debit — drop it once (idempotent).
        await conn.execute(text("ALTER TABLE account_master DROP COLUMN IF EXISTS lowest_credit"))

        # BI/reporting views — see _VIEWS above. MUST run LAST in this transaction: Postgres
        # refuses to ALTER COLUMN TYPE / DROP COLUMN on a column any view depends on (e.g.
        # vw_merchant_report references users.merchant_role, which the ALTER above widens), so
        # every column-shape change in this block has to happen before views are (re)created.
        # CREATE OR REPLACE VIEW always reflects the current definition, so no IF NOT EXISTS guard.
        for view_name, view_sql in _VIEWS:
            await conn.execute(text(f"CREATE OR REPLACE VIEW {view_name} AS {view_sql}"))

    # ── Performance indexes + enum values (both must run outside a txn block) ──
    autocommit = engine.execution_options(isolation_level="AUTOCOMMIT")
    async with autocommit.connect() as conn:
        # CREATE INDEX CONCURRENTLY cannot run in a transaction and must not abort startup
        # if one fails (e.g. a prior interrupted build left an INVALID index): log & continue,
        # each is retried on the next startup. IF NOT EXISTS makes an already-built index a no-op.
        for name, table, cols, *unique in _NEW_INDEXES:
            # An optional 4th element marks the index UNIQUE (a partial one carries its own
            # WHERE inside `cols`). Everything else about the build is unchanged.
            kind = "UNIQUE INDEX" if (unique and unique[0]) else "INDEX"
            try:
                await conn.execute(
                    text(f"CREATE {kind} CONCURRENTLY IF NOT EXISTS {name} ON {table} {cols}")
                )
            except Exception as exc:  # noqa: BLE001 — never let index creation block boot
                import logging
                logging.getLogger("migrate").warning("index %s not created: %s", name, exc)
        for existing_label, new_label in _NEW_ENUM_VALUES:
            typname = (
                await conn.execute(
                    text(
                        "SELECT t.typname FROM pg_type t "
                        "JOIN pg_enum e ON e.enumtypid = t.oid "
                        "WHERE e.enumlabel = :label LIMIT 1"
                    ),
                    {"label": existing_label},
                )
            ).scalar()
            if typname:
                await conn.execute(
                    text(f'ALTER TYPE "{typname}" ADD VALUE IF NOT EXISTS \'{new_label}\'')
                )
