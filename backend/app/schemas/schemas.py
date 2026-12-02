from datetime import datetime, date
from typing import Optional
from pydantic import BaseModel, EmailStr
from app.models.models import UserRole, RiskLevel, TxType, TxStatus, AccountType


# ─── User Schemas ─────────────────────────────────────────────────────────────
class UserBase(BaseModel):
    username: str
    email: str
    name: str
    role: UserRole
    phone: Optional[str] = None
    active: bool = True
    pay_in: Optional[str] = None
    pay_out: Optional[str] = None
    settlement: Optional[str] = None
    pay_in_fee: Optional[float] = None
    pay_out_fee: Optional[float] = None
    balance: Optional[float] = None
    risk: Optional[RiskLevel] = None
    profile: Optional[str] = None
    merchant_role: Optional[str] = None


class UserCreate(UserBase):
    password: str


class UserOut(UserBase):
    id: int
    created: date
    created_at: Optional[datetime] = None

    class Config:
        from_attributes = True


class UserToggle(BaseModel):
    active: bool


class ChangePasswordRequest(BaseModel):
    current_password: str
    new_password: str


class ProfileUpdateRequest(BaseModel):
    email: Optional[str] = None
    phone: Optional[str] = None               # own contact number (used for WhatsApp notifications)
    new_password: Optional[str] = None
    current_password: Optional[str] = None
    avatar: Optional[str] = None
    whatsappEnabled: Optional[bool] = None   # "Receive WhatsApp Notifications" preference


# ─── Auth Schemas ─────────────────────────────────────────────────────────────
class Token(BaseModel):
    access_token: str
    token_type: str
    user: UserOut


class TokenData(BaseModel):
    user_id: Optional[int] = None


class OtpVerifyRequest(BaseModel):
    otpToken: str
    code: str


class OtpResendRequest(BaseModel):
    otpToken: str


class OtpConfigRequest(BaseModel):
    enabled: bool


class ForgotPasswordRequest(BaseModel):
    username: str


class VerifyResetOtpRequest(BaseModel):
    resetToken: str
    code: str


class ResetPasswordRequest(BaseModel):
    confirmedToken: str
    newPassword: str


class AdminResetPasswordRequest(BaseModel):
    new_password: str


# ─── News Schemas ─────────────────────────────────────────────────────────────
class NewsIn(BaseModel):
    section: str = "Announcements"
    category: str = "Announcements"
    title: str
    body: str = ""
    image: Optional[str] = None
    published: bool = True
    featured: bool = False
    priority: str = "Normal"
    publish_date: Optional[date] = None


# ─── Blog Schemas ─────────────────────────────────────────────────────────────
class BlogIn(BaseModel):
    title: str
    category: str = "Announcements"
    short_description: Optional[str] = None
    content: str = ""
    cover_image: Optional[str] = None
    publish_date: Optional[date] = None
    status: str = "DRAFT"          # DRAFT | PUBLISHED


class BlogStatusIn(BaseModel):
    status: str                    # DRAFT | PUBLISHED


# ─── Transaction Schemas ──────────────────────────────────────────────────────
class TransactionOut(BaseModel):
    id: str
    ref: str
    type: TxType
    amount: float
    status: TxStatus
    merchantId: int
    merchant: str
    date: str
    time: str
    depositType: Optional[str] = None
    member: Optional[str] = None
    memberId: Optional[str] = None
    bank: Optional[str] = None
    merchantProof: Optional[str] = None
    merchantRef: Optional[str] = None
    adminProof: Optional[str] = None
    adminRef: Optional[str] = None
    adminBankDetails: Optional[str] = None
    adminUpiId: Optional[str] = None

    class Config:
        from_attributes = True


class DepositCreate(BaseModel):
    amount: float
    depositType: str
    memberName: str
    memberId: str
    segment: str = "A"
    # Sent by the form for backwards compatibility and DELIBERATELY IGNORED: NEW/OLD is derived
    # from the account's own deposit history server-side (services/member_account), so a browser
    # cannot declare a funded account new. The computed value is returned on the response.
    profile: str = "NEW"
    senderUpiId: Optional[str] = None   # merchant's own UPI the payment is sent from (UPI deposits)
    # SAVINGS / CURRENT for the member's sending account. Required only the first time an account
    # is seen (and once for a legacy row that predates the field); afterwards the saved value wins
    # and anything sent here is ignored.
    accountType: Optional[str] = None
    # Type-specific fields for CASH (village/city/mobile) and CRYPTO (walletAddress/network/txHash).
    depositDetails: Optional[dict] = None
    proof: Optional[str] = None
    proofs: Optional[list[str]] = None  # proof/slip files (data URLs) — any number; each is size/type validated
    # Selected/added merchant bank account sent to admin with the request
    accountHolder: Optional[str] = None
    accountNumber: Optional[str] = None
    ifsc: Optional[str] = None
    bankName: Optional[str] = None
    branch: Optional[str] = None
    utr: Optional[str] = None
    notes: Optional[str] = None
    riskAnalysis: bool = False
    saveBankAccount: bool = False
    # "Send To Approval" (demo only): the chosen Authorized Approver (a Supervisor/Manager of the
    # merchant's own business). Ignored on Production, where the section is not shown.
    sentForApproval: bool = False
    approverUserId: Optional[int] = None


class WithdrawalCreate(BaseModel):
    amount: float
    memberId: str
    memberName: Optional[str] = None   # captured/auto-filled membership name (Change 10)
    # Payout mode + its mode-specific fields (BANK / UPI / CASH / CRYPTO).
    payoutMode: Optional[str] = None
    payoutDetails: Optional[dict] = None
    accountHolder: Optional[str] = None
    accountNumber: Optional[str] = None
    ifsc: Optional[str] = None
    bankName: Optional[str] = None
    branch: Optional[str] = None
    proof: Optional[str] = None
    proofs: Optional[list[str]] = None  # proof/slip files (data URLs) — any number; each is size/type validated
    utr: Optional[str] = None
    notes: Optional[str] = None
    saveBankAccount: bool = False
    # Same rule as the deposit form: only consulted when the account has no recorded type.
    accountType: Optional[str] = None
    # "Send To Approval" (demo only): the chosen Authorized Approver (a Supervisor/Manager of the
    # merchant's own business). Ignored on Production, where the section is not shown.
    sentForApproval: bool = False
    approverUserId: Optional[int] = None


class SettlementCreate(BaseModel):
    """A settlement is paid to the merchant/company itself (e.g. Bellagio), never to an
    individual member — so no Membership ID / Member Name is captured. The Supervisor picks
    HOW the company is paid (`settlementMethod`) and fills that method's fields, which travel
    in `settlementDetails` exactly as a withdrawal's payoutDetails do."""
    amount: float
    settlementMethod: Optional[str] = None    # BANK | CASH — mandatory (validated in the route)
    # Method-specific fields. BANK → accountHolder / accountNumber / ifsc / bankName / branch /
    # accountType / country; CASH → village / city / state / pinCode / mobile / collectionAddress.
    settlementDetails: Optional[dict] = None
    # Bank-transfer destination, also sent top-level so it lands on the dedicated transaction
    # columns — the same shape the withdrawal payout path uses.
    accountHolder: Optional[str] = None
    accountNumber: Optional[str] = None
    confirmAccountNumber: Optional[str] = None
    ifsc: Optional[str] = None
    bankName: Optional[str] = None
    branch: Optional[str] = None
    proof: Optional[str] = None
    proofs: Optional[list[str]] = None  # proof/slip files (data URLs) — any number; each is size/type validated


class AccountSubmitRequest(BaseModel):
    adminRef: Optional[str] = None
    # RETIRED: per-deposit images. Kept on the schema only so a stale client that still sends one is
    # refused with a clear 400 instead of having the file silently dropped. The merchant's Account
    # Details Image comes from the receiving account (Account Management), never from this request.
    adminProof: Optional[str] = None
    # Refused for an account-backed deposit (the image is the account details); still used by the
    # deposit types that do not use an Account Details Image, such as CDM.
    adminBankDetails: Optional[str] = None
    adminBankImage: Optional[str] = None
    adminUpiId: Optional[str] = None
    # CARD deposits only: the payment gateway link the Admin pastes in place of an account.
    paymentLink: Optional[str] = None


class AccountOverrideRequest(BaseModel):
    """Admin-only: send an explicitly-requested account that is over its configured credit limit.

    ``adminRef`` is the managed account the Admin has deliberately chosen (the same reference the
    normal account-submit takes). ``reason`` is mandatory — the backend rejects an empty or
    whitespace-only reason regardless of what the client sends, so it is never trusted to the UI."""
    adminRef: str
    reason: str


class SlipRequest(BaseModel):
    merchantProof: Optional[str] = None
    # Any number of slip files. They are ADDED to whatever the request already carries — a later
    # upload never replaces an earlier one.
    merchantProofs: Optional[list[str]] = None  # proof/slip files (data URLs)
    merchantRef: Optional[str] = None
    # CDM deposits only: the two values printed on the machine's receipt. The ATM ID identifies the
    # machine; the transaction number is the one it printed for this deposit. Two different lines of
    # the same slip — neither is derived from the other, and neither is the request's own reference.
    atmId: Optional[str] = None
    txnNo: Optional[str] = None
    # CDM deposits only: the two values printed on the machine's receipt. The ATM ID identifies the
    # machine; the transaction number is the one it printed for this deposit. Two different lines of
    # the same slip — neither is derived from the other, and neither is the request's own reference.
    atmId: Optional[str] = None
    txnNo: Optional[str] = None
    # "Send To Approval" (demo only): the Authorized Approver chosen at this slip step for UPI/bank
    # deposits, once the proof has uploaded. Ignored on Production.
    approverUserId: Optional[int] = None


class CompleteRequest(BaseModel):
    adminProof: Optional[str] = None  # payment receipt image for withdrawals/settlements
    # Several receipts for one payout (a split transfer, a multi-page settlement) — any number.
    # Appended to what the transaction already holds; `adminProof` remains the first of them.
    adminProofs: Optional[list[str]] = None
    adminUtr: Optional[str] = None    # agent's payment UTR number
    # ── Withdrawal payout details (Feature 2) ─────────────────────────────────────
    # How the withdrawal was actually paid, and from which managed account. All optional so the
    # existing completion call (proof + UTR only) keeps working exactly as before; supplying
    # paymentMethod is what opts a completion into the payout-accounting path.
    paymentMethod: Optional[str] = None       # BANK | MANUAL
    payoutAccountRef: Optional[str] = None    # account_master reference (BANK only)
    manualReference: Optional[str] = None     # operator's offline payment reference (MANUAL only)
    payoutRemarks: Optional[str] = None
    # Idempotency key minted per submission — a replayed "Mark as Done" resolves to the entry
    # already posted instead of debiting a second time.
    clientRequestId: Optional[str] = None


class CdmVerification(BaseModel):
    """The Admin's manual verification of a CDM (Cash Deposit Machine) deposit.

    Two values, and both are things the request does NOT already know: the ATM ID printed on the
    receipt, which names the machine the cash physically went into, and the bank credit reference
    / UTR, which is the credit as it appears on the statement of the assigned account. The deposit
    amount, the receiving account and the merchant's CDM reference are on the request already and
    are shown read-only — asking the Admin to re-type them produced transcription, not verification.

    Both are optional HERE so a partial record can be written; both are required by
    app.services.cdm.blocking_reasons before the deposit can be completed. Submitting this
    completes nothing.
    """
    atmId: Optional[str] = None              # the ATM / machine ID printed on the receipt
    bankCreditRef: Optional[str] = None      # the bank credit reference / UTR evidencing the credit


class ProofsAppend(BaseModel):
    """Attach more payment proofs/slips to a transaction that already exists.

    Purely additive: the files are appended to the set already on the record and nothing else
    about the transaction changes — no status transition, no approval, no completion. It exists
    because a payer may need to supply more evidence than fits in (or was known at) the original
    submission, and because a request body is capped by the reverse proxy, so a large set has to
    arrive over several calls.
    """
    proofs: list[str]


class AccountPayoutModesUpdate(BaseModel):
    """Admin edit of ONE account's payout capability — which transaction modes it can send by.

    An EMPTY list means "every mode", which is the unconfigured default. That is deliberate: a
    capability read as "supports nothing" would disqualify every account on a platform where no
    Admin has configured one and send every withdrawal to the exception queue.
    """
    payoutModes: list[str] = []
    reason: Optional[str] = None


class AccountPayinModesUpdate(BaseModel):
    """Admin edit of ONE account's Payin Mode — which deposit types it may receive.

    Values are the platform's existing deposit_type codes (UPI, IMPS, NEFT, RTGS, CDM, CREDIT_CARD,
    DEBIT_CARD). An EMPTY list means "every mode", the unconfigured default, for the same reason as
    AccountPayoutModesUpdate.
    """
    payinModes: list[str] = []
    reason: Optional[str] = None


class AdjustmentCreate(BaseModel):
    """A manual Credit/Debit adjustment on a managed account (Account Management).

    The frontend's own "Balance After" preview is never trusted: the backend recomputes it from
    the authoritative balance under a row lock. `clientRequestId` is a UUID the form mints once,
    so a double-click or retried request resolves to the adjustment that already exists.
    """
    adjustmentType: str                       # CREDIT | DEBIT
    amount: float
    reason: str
    reference: Optional[str] = None
    remarks: Optional[str] = None
    clientRequestId: Optional[str] = None


class ReasonRequest(BaseModel):
    reason: Optional[str] = None


class RejectRequest(BaseModel):
    reason: str


class RemarkRequest(BaseModel):
    """Reviewer (Supervisor/Manager) action with mandatory free-text remarks."""
    remark: str


class SettlementSupervisorComplete(BaseModel):
    """Supervisor completion of an agent-assigned settlement (demo): mandatory remark +
    settlement proof (image/PDF), plus a UTR for every settlement method except cash (which has
    no bank reference) — the same evidence the Admin supplies at /done."""
    remark: str
    utr: Optional[str] = None
    # At least one of these is required — enforced in the route, which is what lets a client
    # send the set in `proofs` alone. Any number of files; each is validated individually.
    proof: Optional[str] = None   # base64 data-URL, image or PDF
    proofs: Optional[list[str]] = None


class BankAccountCreate(BaseModel):
    accountHolder: str
    accountNumber: str
    ifsc: str
    branch: str
    bankName: Optional[str] = None
    memberId: Optional[str] = None
    accountType: Optional[str] = None   # SAVINGS / CURRENT, recorded once per account


# ─── Admin UPI Schemas ────────────────────────────────────────────────────────
class AdminUpiCreate(BaseModel):
    label: Optional[str] = None
    upiId: str
    accountRef: Optional[str] = None   # the receiving account this UPI belongs to


class AdminUpiLink(BaseModel):
    accountRef: Optional[str] = None


# ─── Account Schemas ──────────────────────────────────────────────────────────
class AccountCreate(BaseModel):
    reference_number: Optional[str] = None
    account_name: str
    account_number: str
    ifsc_code: str
    bank_name: str
    branch: str
    account_type: AccountType
    status: str = "ACTIVE"
    merchant_id: Optional[int] = None
    upiId: Optional[str] = None   # optional UPI to link to this account on creation
    # The account's PER-TRANSACTION Highest Credit / Highest Debit (₹): the cap on ONE deposit and
    # ONE withdrawal respectively. The Highest Debit value also seeds the FIXED low-debit alert
    # threshold. Highest Debit is REQUIRED for an ACTIVE account — 0 means "unconfigured", and an
    # unconfigured account is never chosen to pay.
    highest_credit: Optional[float] = 0.0
    highest_debit: Optional[float] = 0.0
    # The account's CUMULATIVE daily bank limits (₹): the most it may RECEIVE / SEND in total across
    # one IST calendar day. Separate from the per-transaction caps above and enforced independently
    # by the allocation engines. 0 = "unconfigured"; the daily credit limit is required for an
    # account to be auto-allocated a deposit, the daily debit limit for it to be auto-allocated a
    # payout. Omitted defaults to the per-transaction value at creation (a one-transaction/day
    # account) so a caller that only sends the old two fields still produces a usable account.
    bank_daily_credit_limit: Optional[float] = None
    bank_daily_debit_limit: Optional[float] = None
    # Which transaction modes this account can pay out by (UPI / IMPS / NEFT / RTGS). Empty or
    # omitted means every mode — see AccountPayoutModesUpdate.
    payout_modes: Optional[list[str]] = None
    # Which deposit types this account may receive (Payin Mode). Empty or omitted = every mode —
    # see AccountPayinModesUpdate.
    payin_modes: Optional[list[str]] = None
    # The Admin's "Own Account" classification. Yes = preferred for DEPOSITS of customers with
    # more than 5 successful deposits, among accounts that are already eligible (see
    # services/deposit_allocation, RULES.OWN_ACCOUNT). It never makes an account eligible.
    is_own_account: bool = False


class AccountLimitsUpdate(BaseModel):
    """Admin edit of one account's configured limits.

    Two kinds, all re-validated server-side (see accounts.update_account_limits) — the browser's
    copy of them is never trusted. Declaring them as ``float`` is the first gate: anything
    non-numeric is rejected before the route runs.

      • highest_credit / highest_debit — PER-TRANSACTION caps (one deposit / one withdrawal).
      • bank_daily_credit_limit / bank_daily_debit_limit — CUMULATIVE daily bank ceilings.

    The two daily fields are optional for backward compatibility: a caller sending only the
    original two fields (an older client) is treated as leaving the daily ceilings unchanged, so an
    existing integration never silently zeroes an account's daily capacity.
    """
    highest_credit: float
    highest_debit: float
    bank_daily_credit_limit: Optional[float] = None
    bank_daily_debit_limit: Optional[float] = None
    reason: Optional[str] = None       # optional note carried into the audit trail


class AccountOwnFlagUpdate(BaseModel):
    """Admin edit of one account's "Own Account" classification.

    Its own route rather than a field on AccountLimitsUpdate: the limits edit documents exactly
    what it touches (two money ceilings) and folding an unrelated flag into it would make that
    promise false. Both remain Admin-only and both are audited.
    """
    is_own_account: bool
    reason: Optional[str] = None


class AccountCdmLimitUpdate(BaseModel):
    """Admin edit of one account's CDM daily limit.

    Its own route and its own field for the same reason AccountOwnFlagUpdate is separate: the
    Highest Credit / Highest Debit edit documents exactly what it touches, and folding a third,
    independent ceiling into it would make that promise false. The CDM limit is never derived from
    either of those two and changing it never changes them.

    0 means UNCONFIGURED — no CDM capacity — which is the same convention the other two use.
    """
    cdm_daily_limit: float
    reason: Optional[str] = None       # optional note carried into the audit trail


class AccountCdmLimitUpdate(BaseModel):
    """Admin edit of one account's CDM daily limit.

    Its own route and its own field for the same reason AccountOwnFlagUpdate is separate: the
    Highest Credit / Highest Debit edit documents exactly what it touches, and folding a third,
    independent ceiling into it would make that promise false. The CDM limit is never derived from
    either of those two and changing it never changes them.

    0 means UNCONFIGURED — no CDM capacity — which is the same convention the other two use.
    """
    cdm_daily_limit: float
    reason: Optional[str] = None       # optional note carried into the audit trail


class AccountDetailsImageUpload(BaseModel):
    """Admin upload (or replacement) of one account's Account Details Image.

    ``image`` is a base64 data URL — JPG, JPEG, PNG or WEBP, 5 MB at most, and its bytes must be
    the image type it claims to be (app.core.uploads.validate_image_content).

    ``reason`` is MANDATORY when the account already has an image of this kind (a replacement) and
    ignored on a first upload. Enforced server-side (services/account_details_image.put).
    """
    image: str
    reason: Optional[str] = None


# ─── Support Chat Schemas ─────────────────────────────────────────────────────
class SupportMessageCreate(BaseModel):
    merchant_id: Optional[int] = None  # required when sent by a support agent
    content: str = ""                  # may be empty when an attachment is present
    attachment: Optional[str] = None   # base64 data-URL (image/document)
    attachment_name: Optional[str] = None


class SupportMessageOut(BaseModel):
    id: int
    merchant_id: int
    sender: str
    sender_name: str
    content: str
    read: bool
    created_at: datetime

    class Config:
        from_attributes = True


# ─── Support Management Schemas ───────────────────────────────────────────────
class SupportMemberCreate(BaseModel):
    username: str
    password: str
    email: str
    fullName: str
    phone: Optional[str] = None
    department: Optional[str] = None
    shift: Optional[str] = None
    status: Optional[str] = "Active"          # "Active" | "Inactive"
    merchantIds: list[int] = []


class SupportMemberUpdate(BaseModel):
    fullName: Optional[str] = None
    email: Optional[str] = None
    phone: Optional[str] = None
    department: Optional[str] = None
    shift: Optional[str] = None


class AssignMerchantsRequest(BaseModel):
    merchantIds: list[int] = []


class AvailabilityRequest(BaseModel):
    availability: str                          # "AVAILABLE" | "BUSY" | "ON_BREAK"


class SupportConfigUpdate(BaseModel):
    maxActiveConversations: Optional[int] = None
    strategy: Optional[str] = None             # "LEAST_ACTIVE" | "ROUND_ROBIN"


class ReassignConversationRequest(BaseModel):
    supportId: int


# ─── AI Schemas ───────────────────────────────────────────────────────────────
class AIMessage(BaseModel):
    role: str
    content: str


class AIChatRequest(BaseModel):
    messages: list[AIMessage]


class AIChatResponse(BaseModel):
    reply: str


# ─── Agent Master Schemas (Agent Management → Agents) ─────────────────────────
# camelCase in/out to match the frontend convention (see the route serializer). Field
# validation (required, exactly-3-char code, non-negative fees, category enum) is enforced
# in the route so error messages stay user-friendly.
class AgentCreate(BaseModel):
    fullName: str
    country: str
    state: str
    location: str
    mobile: Optional[str] = None
    mobileCode: Optional[str] = None          # dial code, e.g. "+91"
    email: Optional[str] = None
    currency: str
    dateOfCreation: Optional[str] = None          # IST YYYY-MM-DD; defaults to today
    reference: Optional[str] = None
    # Per-leg fees, set manually. Deposit -> payInFee, withdrawal -> payOutFee,
    # settlement -> settlementFee. These replace the retired single feesPct.
    payInFee: float
    payOutFee: float
    settlementFee: float
    # No longer collected by the Create Agent form — the per-leg codes below are what prefix an
    # agent's transactions. Optional so the form can omit it; the route derives a free one, since
    # the column is NOT NULL and unique within the business. A caller that sends one still sets it.
    transactionCode: Optional[str] = None         # exactly 3 alphabetic chars when supplied
    # Reference-code prefixes for this agent's three legs (e.g. DEP / WIT / SET). Mandatory: every
    # reference number and transaction code the agent's transactions get is built from them, and
    # each leg then numbers independently. Up to 3 alphanumeric chars, stored uppercased.
    depositCode: str
    withdrawalCode: str
    settlementCode: str
    category: str                                 # CASH | BANK_TRANSFER | CRYPTO
    notes: Optional[str] = None
    riskAnalysis: bool = False
    sendForApproval: bool = False


class AgentUpdate(BaseModel):
    mobileCode: Optional[str] = None          # dial code, e.g. "+91"
    # Agent ID and Transaction Code are immutable — intentionally absent here.
    fullName: Optional[str] = None
    country: Optional[str] = None
    state: Optional[str] = None
    location: Optional[str] = None
    mobile: Optional[str] = None
    email: Optional[str] = None
    currency: Optional[str] = None
    reference: Optional[str] = None
    payInFee: Optional[float] = None
    payOutFee: Optional[float] = None
    settlementFee: Optional[float] = None
    # Editable, unlike transactionCode: agents that predate the configuration were seeded with the
    # legacy AGD/AGW/AGS prefixes and need a way to be given real ones. Changing a code only affects
    # transactions created afterwards — existing references keep the code they were issued under.
    depositCode: Optional[str] = None
    withdrawalCode: Optional[str] = None
    settlementCode: Optional[str] = None
    category: Optional[str] = None
    notes: Optional[str] = None
    riskAnalysis: Optional[bool] = None
    status: Optional[str] = None                   # ACTIVE | INACTIVE


class AgentStatusUpdate(BaseModel):
    status: str                                    # ACTIVE | INACTIVE


# ─── Agent Account Schemas (Agent Management → Agent Accounts) ────────────────
# One agent → many accounts (Bank / UPI / QR / Crypto). Type-specific fields are all optional
# on the wire; the route validates the ones required for the chosen accountType.
class AgentAccountCreate(BaseModel):
    accountType: str                               # BANK | UPI | QR | CRYPTO
    label: Optional[str] = None
    currency: Optional[str] = None                 # defaults to the agent's currency
    notes: Optional[str] = None
    isDefault: bool = False
    # Bank
    accountHolder: Optional[str] = None
    accountNumber: Optional[str] = None
    ifsc: Optional[str] = None
    bankName: Optional[str] = None
    branch: Optional[str] = None
    # UPI
    upiId: Optional[str] = None
    upiHolder: Optional[str] = None
    # QR
    qrImage: Optional[str] = None                  # base64 data-URL
    qrLinkedRef: Optional[str] = None
    # Crypto
    walletAddress: Optional[str] = None
    cryptoNetwork: Optional[str] = None
    cryptoAsset: Optional[str] = None


class AgentAccountUpdate(BaseModel):
    # accountType and accountRef are immutable — intentionally absent.
    label: Optional[str] = None
    currency: Optional[str] = None
    notes: Optional[str] = None
    status: Optional[str] = None                    # ACTIVE | INACTIVE
    accountHolder: Optional[str] = None
    accountNumber: Optional[str] = None
    ifsc: Optional[str] = None
    bankName: Optional[str] = None
    branch: Optional[str] = None
    upiId: Optional[str] = None
    upiHolder: Optional[str] = None
    qrImage: Optional[str] = None
    qrLinkedRef: Optional[str] = None
    walletAddress: Optional[str] = None
    cryptoNetwork: Optional[str] = None
    cryptoAsset: Optional[str] = None


class AgentAccountStatusUpdate(BaseModel):
    status: str                                    # ACTIVE | INACTIVE


# ─── Agent Assignment Schemas (Phase 4 — assign an agent+account to a transaction) ──
class AgentAssignmentCreate(BaseModel):
    agentId: int                                   # AgentMaster.id
    agentAccountId: int                            # AgentAccount.id (must belong to the agent)
    paymentMethod: Optional[str] = None            # account type BANK|UPI|QR|CRYPTO (cross-checked)


# ─── Secure Payment Link Schemas ──────────────────────────────────────────────
class SecureLinkCreate(BaseModel):
    """Merchant creates a deposit + secure link. Only the player reference and amount are supplied;
    the receiving bank account is chosen by the platform and never returned to the merchant."""
    playerReference: str
    amount: float


class SecureProofSubmit(BaseModel):
    """Player submits a UTR + payment screenshot from the hosted page."""
    utr: str
    proof: Optional[str] = None
    proofs: Optional[list[str]] = None             # screenshot(s) as data URLs — type/size validated


class SecureVerify(BaseModel):
    """Admin approve/reject of a submitted secure deposit. A rejection remark is mandatory
    (enforced in the route)."""
    decision: str                                  # "approve" | "reject"
    remark: Optional[str] = None


class SecureRevoke(BaseModel):
    reason: Optional[str] = None


class SecureAccountSelect(BaseModel):
    """Admin selects the receiving bank account and generates the link for a pending request."""
    accountRef: str


class SecureReplace(BaseModel):
    """Admin revokes a link and issues a replacement bound to a newly selected account."""
    accountRef: str
    reason: Optional[str] = None
