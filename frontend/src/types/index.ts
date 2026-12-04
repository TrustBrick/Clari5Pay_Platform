export type UserRole = 'SUPER_ADMIN' | 'ADMIN' | 'MERCHANT' | 'SUPPORT_AGENT';

export interface User {
  id: number;
  username: string;
  password?: string;
  role: UserRole;
  email: string;
  name: string;
  phone?: string;
  avatar?: string | null;
  active: boolean;
  locked?: boolean;
  lockedUntil?: string | null;
  failedAttempts?: number;
  created: string;
  createdAt?: string | null;
  createdBy?: number | null;
  lastLogin?: string | null;   // set on every successful login; shown in the profile popup
  // Merchant-only fields
  payIn?: string;
  payOut?: string;
  settlement?: string;
  payInFee?: number;
  payOutFee?: number;
  settlementFee?: number;
  country?: string | null;   // merchant company country (business-level)
  fullName?: string | null;  // personal name for a merchant user (distinct from business name)
  balance?: number;
  risk?: 'LOW' | 'MEDIUM' | 'HIGH';
  profile?: string;
  merchantRole?: MerchantRole | string | null;
  merchantCode?: string | null;   // serial Merchant ID, e.g. MID000001
  whatsappEnabled?: boolean;       // "Receive WhatsApp Notifications" preference (internal users)
  // Admin support duty: null = not on support duty (the default). Distinct from the support
  // portal's supportAvailability, which cannot express "opted out".
  // Admin support duty. null = never opened the control, which counts as AVAILABLE while
  // signed in; 'OFF' is an explicit opt-out and never counts.
  supportDuty?: 'AVAILABLE' | 'BUSY' | 'ON_BREAK' | 'OFF' | null;
  // Super Admin monitoring
  merchantCount?: number;
}

export type MerchantRole = 'DEO' | 'DEPOSIT_OPERATOR' | 'WITHDRAWAL_OPERATOR' | 'SUPERVISOR' | 'MANAGER';

export interface AuditLogEntry {
  id: number;
  userId: number | null;
  username: string;
  role: string | null;
  action: string;
  entityType: string | null;
  entityId: string | null;
  oldValue: string | null;
  newValue: string | null;
  reason: string | null;
  ip: string | null;
  location?: string | null;
  createdAt: string;
}

export interface MerchantBankAccount {
  id: number;
  memberId?: string | null;
  accountHolder: string;
  accountNumber: string;
  ifsc: string;
  branch: string;
  bankName?: string | null;
  upiId?: string | null;
  isDefault?: boolean;
  /** SAVINGS / CURRENT — null when this account predates the field and must be asked for once. */
  accountType?: 'SAVINGS' | 'CURRENT' | null;
  accountTypeLabel?: string | null;
}

/** What the server knows about one member sending account, asked before the form renders.
 *  Both `profile` and `accountType` are the SERVER's answer — the form displays them, it never
 *  decides them. */
export interface MemberAccountView {
  accountId: number | null;
  exists: boolean;
  accountType: 'SAVINGS' | 'CURRENT' | null;
  accountTypeLabel: string | null;
  /** True only when the type has never been recorded — a new account, or a legacy row. */
  needsAccountType: boolean;
  /** NEW until this exact account has funded at least one received deposit. */
  profile: 'NEW' | 'OLD';
  successfulDeposits: number;
  bankName: string | null;
  branch: string | null;
  accountHolder: string | null;
  accountNumber: string | null;
  upiId: string | null;
}

export type TxStatus =
  | 'PENDING'
  | 'ADMIN_APPROVED'
  | 'COMPLETED'
  | 'SUCCESSFUL'
  | 'REJECTED'
  | 'SA_REJECTED'
  | 'CANCELLED'
  | 'ACCOUNT_REQUESTED'
  | 'ACCOUNT_SUBMITTED'
  | 'SLIP_SUBMITTED'
  // Supervisor (deposit) / Manager (withdrawal) review-gate workflow.
  | 'PENDING_APPROVAL'
  | 'SUPERVISOR_REVIEW'
  | 'MANAGER_REVIEW'
  | 'RESUBMITTED'
  | 'DEPOSITED'
  // RETIRED — a request automation could not place is now ACCOUNT_REQUESTED. Kept only so an old
  // stored value still type-checks; the API reports it as ACCOUNT_REQUESTED.
  | 'NO_ELIGIBLE_ACCOUNT';

export type TxType =
  | 'DEPOSIT'
  | 'WITHDRAWAL'
  | 'SETTLEMENT'
  | 'DEPOSIT_REQUEST'
  | 'WITHDRAWAL_REQUEST'
  | 'SETTLEMENT_REQUEST';

// The receiving account the deposit allocation engine selected and sent to the merchant. Exactly
// what the merchant needs in order to pay — no capacity figures, no ranking, no other candidate.
export interface AllocatedAccount {
  bankName: string;
  accountName: string;
  accountType: string;
  referenceNumber: string;
  accountNumber?: string;   // omitted on a UPI allocation
  ifsc?: string;            // omitted on a UPI allocation
  branch?: string;          // omitted on a UPI allocation
  upiId?: string;           // present only when the deposit is paid to a linked UPI
}

// One account's share of a withdrawal's payout, as allocated by the withdrawal engine. A
// withdrawal normally has ONE leg; where no single eligible account could carry the amount it has
// several, and they always sum to exactly the requested amount. The account number is masked
// except in an Admin payload.
export interface PayoutLeg {
  legNo: number;
  accountRef: string;
  accountName: string | null;
  bankName: string | null;
  accountNumber: string | null;
  ifsc: string | null;
  branch: string | null;
  accountType: string | null;
  transactionMode: string | null;
  amount: number;
  status: 'ALLOCATED' | 'PAID' | 'RELEASED';
  ledgerEntryRef: string | null;
  allocatedAt: string | null;
  allocatedAtIst: string | null;
  paidAt: string | null;
  // ADMIN-ONLY, and present ONLY on the admin allocation endpoint (capacity=true server-side).
  // These are the account's daily debit position at the moment it was chosen; they never travel
  // on a merchant payload, so treat them as optional everywhere.
  highestDebit?: number;
  debitUsedToday?: number;
  remainingCapacity?: number;   // what the account has left AFTER this leg
  remainingBefore?: number;     // what it had before this leg was allocated
  availableBalance?: number;
}

// One automatic PAYOUT allocation decision (GET /api/transactions/{id}/payout-allocation —
// ADMIN ONLY). Carries every account's daily debit position and available balance at the moment
// of the decision, so it is never part of a merchant-facing payload.
export interface PayoutAllocationDecision {
  transactionRef: string;
  outcome: 'ALLOCATED' | 'SPLIT' | 'NO_ACCOUNT';
  legCount: number | null;
  allocatedAmount: number | null;
  accountRef: string | null;
  accountName: string | null;
  bankName: string | null;
  requestedAmount: number;
  transactionMode: string | null;
  highestDebit: number | null;
  debitUsedToday: number | null;
  remainingCapacity: number | null;
  availableBalance: number | null;
  rule: string | null;
  reason: string | null;
  failureCode: string | null;
  candidatesConsidered: number | null;
  candidatesEligible: number | null;
  detail?: Record<string, unknown> | null;
  createdAtIst: string | null;
}

export interface PayoutAllocation {
  decision: PayoutAllocationDecision | null;
  legs: PayoutLeg[];
  allocatedTotal: number | null;
  requestedAmount: number;
  transactionMode: string | null;
  accountCount?: number;
  // Distinct banks in allocation order. More than one means the engine could not cover the
  // amount inside a single bank and combined across them.
  banks?: string[];
  crossBank?: boolean;
  // Failure only: what every eligible account could cover between them, and the gap.
  totalUsableCapacity?: number | null;
  shortfall?: number | null;
}

// One automatic-allocation decision (GET /api/transactions/{id}/allocation — ADMIN ONLY).
// Carries the account's daily credit position at the moment of the decision, so it is never part
// of a merchant-facing payload.
export interface AllocationDecision {
  transactionRef: string;
  outcome: 'ALLOCATED' | 'NO_ACCOUNT';
  accountRef: string | null;
  accountName: string | null;
  bankName: string | null;
  requestedAmount: number;
  highestCredit: number | null;
  creditUsedToday: number | null;
  remainingCapacity: number | null;
  rule: string | null;
  reason: string | null;
  customerType: string | null;
  candidatesConsidered: number | null;
  candidatesEligible: number | null;
  createdAtIst: string | null;
  // ── Why a request is waiting in ACCOUNT_REQUESTED (Admin-only; never on a merchant payload) ──
  memberId?: string | null;
  memberName?: string | null;
  merchantNote?: string | null;
  /** The engine's failure code (FAIL_*), or null when it allocated. */
  failure?: string | null;
  /** What the merchant's note asked for, and whether it was met. */
  request?: AllocationRequest | null;
  /** The Own Account preference (>5 successful deposits): whether it applied, and each Own Account. */
  ownAccount?: OwnAccountDecision | null;
}

export interface OwnAccountDecision {
  successfulDeposits: number;
  threshold: number;
  triggered: boolean;
  candidates: number;
  eligible: number;
  fallbackEligible: number;
  selectedIsOwn: boolean | null;
  accounts: Array<{ accountRef: string; accountName: string | null; bankName: string | null;
                    eligible: boolean; rejectReason: string | null; why: string | null }>;
}

/** One account as the engine measured it for a decision (Admin-only). */
export interface AllocationAccountSnapshot {
  accountRef: string;
  accountName: string | null;
  bankName: string | null;
  status: string | null;
  highestCredit: number;
  bankDailyCreditLimit: number;
  creditUsedToday: number;
  remainingCapacity: number;
  customersServed?: number;
  eligible: boolean;
  rejectReason: string | null;
}

/** The note's request, as parsed: an exact account, the same/last account, or a bank. */
export interface AllocationRequest {
  type: 'EXACT_ACCOUNT' | 'SAME_ACCOUNT' | 'BANK' | null;
  matchedText?: string | null;
  match?: string | null;             // ACCOUNT_ID | ACCOUNT_NUMBER | ACCOUNT_ENDING | ACCOUNT_NAME | UNSPECIFIED
  identifier?: string | null;
  accountStatus?: 'RESOLVED' | 'NOT_FOUND' | 'AMBIGUOUS' | null;
  candidates?: string[];
  accountRef?: string | null;
  bankName?: string | null;
  sameAccountRef?: string | null;
  fulfilled?: boolean | null;
  account?: AllocationAccountSnapshot | null;
  bankAccounts?: AllocationAccountSnapshot[];
}

/** The Admin's manual verification of a CDM (Cash Deposit Machine) deposit.
 *
 *  A CDM receipt is an image and proves nothing on its own, so the money is released by one
 *  thing: `checks.bankCreditConfirmed` — an Admin having seen the cash land in the assigned
 *  account. `canComplete` is the server's own answer, and `blockingReasons` says what is still
 *  missing; the UI shows them rather than re-deriving the rule. */
export interface CdmVerification {
  // What the Admin records, and what the server requires before a CDM deposit can be completed.
  atmId?: string | null;              // the ATM / machine ID printed on the receipt
  bankCreditRef?: string | null;      // the bank credit reference / UTR evidencing the credit
  // Whether the merchant has uploaded the CDM receipt. The two values above are read off that
  // receipt and off a bank credit that cannot exist before it, so they are not asked for until
  // this is true — the server decides the moment, not the screen.
  receiptUploaded?: boolean;
  bankCreditConfirmed?: boolean;      // derived from bankCreditRef, not asserted separately
  // ── Historical only. Written by the previous six-box regime, still returned so an old record
  //    keeps showing everything it recorded. Nothing writes these and nothing requires them. ──
  checks?: {
    receiptVerified: boolean;
    amountMatches: boolean;
    accountMatches: boolean;
    dateChecked: boolean;
    referenceChecked: boolean;
    bankCreditConfirmed: boolean;
  };
  cdmReference?: string | null;
  depositedOn?: string | null;
  remarks?: string | null;
  verifiedAmount?: number | null;
  verifiedAccountRef?: string | null;
  verifiedBy?: string | null;
  verifiedByUsername?: string | null;
  verifiedAt?: string | null;
  bankCreditConfirmedAt?: string | null;
  canComplete: boolean;
  blockingReasons: string[];
}

export interface Transaction {
  id: string;
  ref: string;
  type: TxType;
  amount: number;
  status: TxStatus;
  merchantId: number;
  merchant: string;
  date: string;
  time: string;
  depositType?: string;
  // Bank/UPI deposits delivered by Secure Payment Link only (absent on every other row).
  // ACTIVE | PROOF_SUBMITTED | EXPIRED | REVOKED | COMPLETED | REJECTED | NO_LINK. `secureLink`
  // is sent only to Admins and the user who raised the deposit, and only while it is usable.
  secureDelivery?: boolean;
  secureStatus?: string | null;
  secureLink?: string | null;
  secureExpiresAt?: string | null;
  member?: string;
  memberId?: string;
  senderUpiId?: string | null;
  /** Savings/Current for the member account this request used, as it stood when raised. */
  accountType?: 'SAVINGS' | 'CURRENT' | null;
  accountTypeLabel?: string | null;
  /** NEW/OLD for that same account — server-decided from its received-deposit history. */
  accountProfile?: 'NEW' | 'OLD' | null;
  bank?: string;
  accountHolder?: string | null;
  accountNumber?: string | null;
  ifsc?: string | null;
  merchantProof?: string | null;
  // Every slip/proof the merchant attached, oldest first. There is no fixed count — read this
  // and fall back to `merchantProof` only for rows written before the array existed.
  merchantProofs?: string[] | null;
  merchantRef?: string | null;
  // CDM deposits: the two values the merchant read off the machine's receipt when they uploaded
  // it. Two separate lines of the same slip — the ATM ID names the machine, the TXN NO is what it
  // printed for this deposit. Null on every other type.
  cdmAtmId?: string | null;
  cdmTxnNo?: string | null;
  adminProof?: string | null;
  // Every payment receipt / settlement proof the Admin attached, oldest first (same fallback).
  adminProofs?: string[] | null;
  // CDM deposits only — the Admin's manual verification record, and whether the server will
  // currently allow completion (with the reasons if not). Null on every other deposit type.
  cdmVerification?: CdmVerification | null;
  adminBankImage?: string | null;     // admin custom bank-details image (detail fetch only)
  hasAdminBankImage?: boolean;        // lightweight flag present in list payloads
  adminRef?: string | null;
  // Account-details TEXT for the receiving account. The server withholds all three from every
  // merchant-side payload of a deposit that uses an Account Details Image (UPI / IMPS / NEFT /
  // RTGS / BANK) — for those the image IS the account details and no text version is ever sent.
  // They still arrive on an ADMIN's own detail fetch, as the internal record of the assignment,
  // and are untouched for Cash, Crypto, Card and CDM.
  adminBankDetails?: string | null;
  adminUpiId?: string | null;
  // The receiving account the allocation engine selected, snapshotted as it stood when it was
  // sent. Present only on auto-allocated deposits; a manually sent or historical request has
  // null here. A UPI allocation carries upiId instead of the bank account number / IFSC / branch.
  allocationSnapshot?: AllocatedAccount | null;
  // Detail fetch only: the Account Details Image uploaded on THIS deposit's receiving account,
  // resolved by the server from the deposit's own account. Null when the deposit shows no account
  // image at all (Cash, Crypto, Card, CDM, or a request with no account assigned yet).
  accountDetailsImage?: DepositAccountImage | null;
  adminUtr?: string | null;
  // Card deposits: the payment gateway link the Admin submitted (Link Requested → Link Submitted).
  paymentLink?: string | null;
  payoutMode?: string | null;
  payoutDetails?: Record<string, string> | null;
  // Recorded at completion by the Admin's Pay & Complete step (null before it, and on every
  // withdrawal completed before the payout-accounting step existed).
  payoutPaymentMethod?: string | null;      // BANK | MANUAL
  payoutAccountRef?: string | null;         // the managed account actually debited
  payoutManualReference?: string | null;
  payoutRemarks?: string | null;
  // The paying account(s) the withdrawal allocation engine selected, attached the moment the
  // request was raised. Empty on a cash/crypto payout (neither comes out of a managed account)
  // and on a withdrawal the engine could not place, which sits in NO_ELIGIBLE_ACCOUNT instead.
  payoutLegs?: PayoutLeg[];
  payoutAllocatedTotal?: number | null;
  payoutTransactionMode?: string | null;
  depositDetails?: Record<string, string> | null;
  qrExpiresAt?: string | null;
  utr?: string | null;
  notes?: string | null;
  riskAnalysis?: boolean;
  highRisk?: boolean;
  rejectReason?: string | null;
  cancelReason?: string | null;
  cancelledBy?: string | null;
  cancelledAt?: string | null;
  // Permanent creator snapshot (stored at creation, survives later profile changes).
  creatorUsername?: string | null;
  creatorRole?: string | null;
  merchantCode?: string | null;
  riskLevel?: string | null;
  // Member/segment context for the Admin details view (segment on the row; the rest derived,
  // detail-fetch only — see get_transaction_detail).
  segment?: string | null;
  memberProfileType?: string | null;   // NEW / OLD (derived from member history)
  memberSegment?: string | null;       // A / B / C / D (this tx's, else member's latest)
  merchantUsername?: string | null;
  merchantBusinessName?: string | null;
  // Review-gate workflow record (Supervisor/Manager → Admin).
  approvedBy?: string | null;
  processedBy?: string | null;
  createdAt?: string | null;
  supervisorName?: string | null;
  supervisorActionAt?: string | null;
  managerName?: string | null;
  managerActionAt?: string | null;
  adminActionAt?: string | null;
  // "Send To Approval" (demo): the Authorized Approver the operator addressed this to (NULL in prod).
  approverUserId?: number | null;
  approverName?: string | null;
  approverRole?: string | null;   // SUPERVISOR / MANAGER — makes the review status display as the chosen role.
  // The approving PERSON, stamped by the review gate. supervisorName/managerName hold the merchant
  // BUSINESS name (every operator at one client shares it), so only these identify an individual.
  approverUsername?: string | null;
  approverFullName?: string | null;
  // Resolved actual usernames of the approval-stage actors (display-only; from get_transaction_detail).
  supervisorUsername?: string | null;
  managerUsername?: string | null;
  adminUsername?: string | null;
  remarksHistory?: RemarkEntry[] | null;
  refPrefix?: string;
  // Agent Management (demo): the assigned Non-EPS agent this request is routed through (NULL in prod).
  assignedAgentId?: number | null;
}

export interface RemarkEntry {
  role: string;
  user: string;
  username?: string;   // actor's actual login username (shown beside the role)
  action: string;
  remark: string;
  at: string;
}

export interface Account {
  id: number;
  referenceNumber: string;
  accountName: string;
  accountNumber: string;
  ifscCode: string;
  bankName: string;
  branch: string;
  accountType: string;
  status: string;
  createdDate: string;
  createdTime: string;
  lastMaintenanceDate?: string | null;
  lastMaintenanceTime?: string | null;
  // Configured account limits (also returned by /balances). Admin-editable from the account's
  // Details popup; they are configuration, never part of any balance calculation.
  // highestCredit / highestDebit are the PER-TRANSACTION caps — the most ONE deposit / ONE
  // withdrawal may be. The allocation engines enforce them per request, server-side.
  highestCredit?: number;
  highestDebit?: number;
  // bankDailyCreditLimit / bankDailyDebitLimit are the CUMULATIVE daily ceilings — the most the
  // account may RECEIVE / SEND in total across one IST day. Enforced independently of the
  // per-transaction caps above; 0 = unconfigured (never auto-allocated).
  bankDailyCreditLimit?: number;
  bankDailyDebitLimit?: number;
  // The largest single debit ever seen leaving this account — what highestDebit used to mean
  // before it became a daily ceiling. Preserved so the change of meaning loses no history, and
  // shown so an Admin choosing a daily limit can see what the account has handled. It never
  // authorises a payout and is not a suggested limit: a day's total is normally several times a
  // single payout.
  observedMaxDebit?: number;
  // Whether a person ever chose the current daily limit. CONFIGURED = yes; NOT_CONFIGURED = none
  // set, so the engine will never choose this account; SUSPICIOUS / UNCONFIRMED = a value
  // inherited from before Highest Debit became a daily limit and still awaiting a decision.
  highestDebitState?: 'CONFIGURED' | 'NOT_CONFIGURED' | 'UNCONFIRMED' | 'SUSPICIOUS';
  highestDebitConfiguredAt?: string | null;
  highestDebitConfiguredBy?: string | null;
  // The Admin's "Own Account" classification. Yes = preferred for deposits of customers with
  // more than 5 successful deposits, among accounts that are already eligible.
  isOwnAccount?: boolean;
  // Which transaction modes this account can PAY OUT by. An account with none configured is
  // returned as all four — unconfigured means fully capable, never unusable.
  payoutModes?: string[];
  payoutModesConfigured?: boolean;
  // Payin Mode — which deposit types this account may RECEIVE (existing deposit_type codes). An
  // account with none configured is returned as every mode — unconfigured means fully capable.
  payinModes?: string[];
  payinModesConfigured?: boolean;
  // Whether an Account Details Image is uploaded on this account. Present on the list / get
  // payloads only (the edit routes omit it) — so treat undefined as "unknown", not as "no image".
  hasAccountDetailsImage?: boolean;
  // Whether a CDM Account Details Image is configured. A separate answer from the one above: an
  // account can carry one, the other, both or neither.
  hasCdmAccountDetailsImage?: boolean;
  // The account's HARD DAILY limit for CDM deposits. 0 = unconfigured = no CDM capacity, the same
  // convention Highest Credit and Highest Debit use. Never derived from either of them.
  cdmDailyLimit?: number;
  merchantName: string;
}

/** The Account Details Image an Admin uploads once against a receiving account. */
export interface AccountDetailsImage {
  referenceNumber: string;
  /** Which of the account's two images this is: 'ACCOUNT' (normal) or 'CDM'. They are configured,
   *  stored, replaced and removed independently, and neither is ever shown for the other. */
  kind?: string;
  hasImage: boolean;
  image: string | null;          // data URL, or a short-lived presigned URL under object storage
  contentType: string | null;
  sizeBytes: number | null;
  uploadedAt: string | null;
  uploadedBy: string | null;
}

/** One audited REPLACEMENT of an account's Account Details Image / CDM image. */
export interface AccountImageReplacement {
  id: number;
  kind: string;
  previousImage: string | null;
  newImage: string | null;
  reason: string;
  changedBy: string | null;
  changedAt: string | null;
}

/** The Account Details Image of the account a deposit was routed to, on its detail payload.
 *  When `hasImage` is false the merchant receives NO account details at all — `message` is the
 *  server's own wording for that state, and nothing is rebuilt from the account record. */
export interface DepositAccountImage {
  accountRef: string;
  /** Which image this deposit receives, decided by its type: a CDM deposit gets the account's CDM
   *  image, everything else the normal one. There is no fallback between them. */
  kind?: string;
  hasImage: boolean;             // false → the account simply has none of THIS kind uploaded
  image: string | null;
  contentType: string | null;
  message?: string | null;       // the not-configured wording; set only when hasImage is false
}

export interface AccountMerchantBalance {
  merchantName: string;
  merchantCode?: string | null;
  deposited: number;
  available: number;        // AB
  runningBalance: number;   // RB
  mab: number;              // MAB
}

export interface AccountBalance {
  referenceNumber: string;
  accountName: string;
  accountHolder: string;
  accountNumber: string;
  ifscCode: string;
  branch: string;
  bankName: string;
  status: string;
  bankDeposited?: number;
  upiDeposited?: number;
  totalDeposited: number;
  highestDeposit?: number;
  lowestDeposit?: number;
  highestCredit?: number;        // PER-TRANSACTION cap on one deposit (Admin-editable)
  highestDebit?: number;         // PER-TRANSACTION cap on one withdrawal (Admin-editable)
  bankDailyCreditLimit?: number; // CUMULATIVE daily bank credit ceiling (Admin-editable)
  bankDailyDebitLimit?: number;  // CUMULATIVE daily bank debit ceiling (Admin-editable)
  // The account's CDM ceiling and where today stands against it. Independent of the credit figures
  // in both directions: only CDM deposits consume it, and consuming it never touches Highest
  // Credit. `cdmLimitConfigured` distinguishes "nothing left today" from "no limit ever granted",
  // because the fix for each is a different action.
  cdmDailyLimit?: number;
  cdmUsedToday?: number;
  cdmRemainingToday?: number;
  cdmLimitConfigured?: boolean;
  isOwnAccount?: boolean;
  // Which transaction modes this account can PAY OUT by. An account with none configured is
  // reported as all four — unconfigured means fully capable, so it is never disqualified.
  payoutModes?: string[];
  payoutModesConfigured?: boolean;
  // Where the account stands against its daily credit limit right now. Display only — the
  // backend recomputes all three from the transaction data before allocating anything.
  creditUsedToday?: number;
  remainingCredit?: number;
  depositsToday?: number;
  // Where the account stands against its daily DEBIT limit right now. Display only — the backend
  // recomputes all of it before allocating any payout.
  debitUsedToday?: number;
  remainingDebit?: number;
  payoutsToday?: number;
  // Money promised to allocated-but-unpaid withdrawals. Shown alongside `available`, never
  // deducted from it: no money has moved yet.
  reservedForPayouts?: number;
  totalFees?: number;
  withdrawals?: number;
  settlements?: number;
  adjustments?: number;     // net of manual credits/debits posted from Account Management
  // Commission (company profit) earned on this account's traffic, split by leg. Reported
  // alongside `available` and NEVER deducted from it — commission does not leave the bank
  // account, so the cash figure legitimately still contains it.
  commissionPayIn?: number;
  commissionPayOut?: number;
  commission?: number;
  available: number;        // deposits − withdrawals − settlements + net manual adjustments
  linkedUpis?: { id: number; label: string; upiId: string; status: string }[];
  userCount?: number;       // distinct users (operators) who deposited into this account
  // Pay-in received by payment mode (UPI / Bank Transfer / CDM / Credit Card / Debit Card / …), for
  // Today / This Month / All Time. Empty modes are absent from each window's map. "Today" and "This
  // Month" roll over with the IST calendar; "All Time" never resets.
  payinByMode?: {
    today: Record<string, number>;
    month: Record<string, number>;
    allTime: Record<string, number>;
  };
  merchants: AccountMerchantBalance[];
}

// One immutable entry in a managed account's accounting ledger (GET /api/accounts/{ref}/ledger).
// Covers both a withdrawal payout debit and a manual Credit/Debit adjustment. `balanceBefore` /
// `balanceAfter` are the server's authoritative snapshot; they are null for a MANUAL/offline
// payout, which is deliberately not tied to any bank account.
export interface AccountLedgerEntry {
  id: number;
  entryRef: string;                                     // ADJ000123 / LED000045
  entryType: 'WITHDRAWAL_PAYOUT' | 'MANUAL_ADJUSTMENT';
  direction: 'CREDIT' | 'DEBIT';
  amount: number;
  accountRef: string | null;
  balanceBefore: number | null;
  balanceAfter: number | null;
  transactionRef: string | null;
  paymentMethod: string | null;                         // BANK | MANUAL (payout entries)
  reason: string | null;
  reference: string | null;
  remarks: string | null;
  description: string | null;
  performedBy: string | null;
  performedByRole: string | null;
  createdAt: string | null;
  createdAtIst: string | null;
  merchantBusiness: string | null;
  memberId: string | null;
}

export interface AccountLedger {
  referenceNumber: string;
  accountName: string;
  balance: number;
  entries: AccountLedgerEntry[];
}

// Account → User → Player drill-down (Account Management popup). A "User" is the merchant
// operator who deposited into the account; a "Player" is the Membership / Player ID (e.g.
// WININ25504) they transacted for. All figures are scoped to the one account.
export interface AccountPlayer {
  playerId: string;
  playerName: string;
  /** True for the row holding deposits that carried no Player ID. Kept as its own row so the
   *  user's total still adds up on screen instead of quietly exceeding the rows beneath it. */
  unattributed?: boolean;
  status: string;            // Active / Inactive (derived from recent activity)
  /** Completed deposits/withdrawals only — the same status rule the account totals use. Counts
   *  are per TRANSACTION, so a split payout with two legs on this account is still one. */
  depositCount: number;
  deposits: number;
  withdrawalCount: number;
  withdrawals: number;       // THIS account's share of each payout, never the whole payout
  createdAt?: string | null;  // ISO (UTC) — rendered in IST
}

export interface AccountUser {
  merchantId: number;
  userName: string;
  userId?: string | null;
  totalPlayers: number;
  /** Summed from `players` — the rows below are the calculation, not a second opinion on it. */
  depositCount: number;
  deposited: number;         // deposited through this account
  withdrawalCount: number;
  withdrawn: number;
  players: AccountPlayer[];
}

export interface AccountUsers {
  referenceNumber: string;
  accountHolder: string;
  accountNumber: string;
  totalUsers: number;
  totalPlayers: number;
  totalDeposited: number;
  totalWithdrawn: number;
  /** Withdrawals out of this account that no User row accounts for, surfaced rather than
   *  absorbed. Non-zero means a row is missing, not that a total is wrong. */
  unattributedWithdrawals: { count: number; amount: number };
  users: AccountUser[];
}

export interface MerchantBalance {
  name: string;
  available: number;
  runningBalance: number;
}

export interface MerchantStats {
  name: string;
  merchantId: number;
  merchantIds: number[];
  username: string;
  email: string;
  payInFee: number;
  payOutFee: number;
  depositCount: number;
  depositAmount: number;
  withdrawalCount: number;
  withdrawalAmount: number;
  settlementCount: number;
  settlementAmount: number;
  // New financial-summary figures (single source of truth — backend compute_balance):
  totalAvailableBalance: number;      // Total Deposits − Total Withdrawals − Total Settlements
  available: number;                  // Available Balance = Total Available Balance − Deposit Commission − Pay-Out Fee
  availableBalance?: number;
  depositCommission: number;
  withdrawalCommission: number;
  settlementCommission: number;
  totalCommission: number;            // Deposit + Withdrawal + Settlement commission
  payoutFee?: number;                 // withdrawalCommission + settlementCommission (Total Pay-Out Fee)
}

// Platform-wide financial summary — the SINGLE source of truth shared by the Admin and
// Super Admin dashboard finance cards (backend /global-summary → compute_global_summary).
// Identical for every admin: these are system-wide totals, not per-admin values.
export interface GlobalSummary {
  totalAvailableBalance: number;
  totalDeposit: number;
  totalWithdrawn: number;
  totalSettled: number;
  depositCommission: number;
  withdrawalCommission: number;
  settlementCommission: number;
  totalCommission: number;
  payoutFee: number;
  available: number;
  availableBalance: number;
  // Crypto Balance module (demo-only; 0 on production) — platform-wide totals, separate
  // from every business figure above. See BalanceSummary for the per-merchant equivalent.
  cryptoDeposits?: number;
  cryptoWithdrawals?: number;
  cryptoBalance?: number;
  availableCrypto?: number;
  cryptoDepositCount?: number;
  cryptoWithdrawalCount?: number;
  pendingCryptoCount?: number;
}

/**
 * Platform-wide transaction counters, aggregated in Postgres (GET /api/transactions/status-counts).
 * `statusCounts[group][STATUS]` is the row count for that type-group and status; a status absent
 * from the map simply has no rows, so read it with `?? 0`.
 */
export interface GlobalStatusCounts {
  statusCounts: {
    deposit: Record<string, number>;
    withdrawal: Record<string, number>;
    settlement: Record<string, number>;
  };
  typeTotals: { deposit: number; withdrawal: number; settlement: number };
  total: number;
}

/**
 * Date-scoped per-business breakdown from GET /api/transactions/merchant-analytics.
 * Counts include every status in the window; amounts are COMPLETED/DEPOSITED only, because
 * fees realise on completion — the same rule the page applied client-side before.
 */
export interface MerchantAnalyticsRow {
  depositCount: number; depositAmount: number; depositTotalAmount: number;
  withdrawalCount: number; withdrawalAmount: number; withdrawalTotalAmount: number;
  settlementCount: number; settlementAmount: number; settlementTotalAmount: number;
}

export interface AdminUpi {
  id: number;
  label: string;
  upiId: string;
  accountRef?: string | null;
  status: string;
  createdDate: string;
  createdTime: string;
}

// Live Support Team availability (GET /api/support/availability) — the header indicator's
// only input. `available` is true only while at least one support member could actually take a
// new conversation right now (online, not Busy/On-Break, below their conversation limit).
export interface SupportPoolStatus {
  available: number;
  online: number;
  total: number;
}

export interface SupportTeamAvailability {
  /** True when at least one person is available in EITHER pool (Customer Support or Admin). */
  available: boolean;
  /** Combined across both pools. */
  availableAgents: number;
  onlineAgents: number;
  totalAgents: number;
  /** Per-pool breakdown, so the indicator can say who is reachable. */
  support?: SupportPoolStatus;
  admin?: SupportPoolStatus;
}

export interface SupportMessage {
  id: number;
  merchantId: number;
  sender: 'MERCHANT' | 'SUPPORT';
  senderName: string;
  content: string;
  attachment?: string | null;        // base64 data-URL (image/document)
  attachmentName?: string | null;
  attachmentType?: string | null;    // MIME
  attachmentSize?: number | null;    // bytes
  read: boolean;
  createdAt: string;
}

export interface NavItem {
  key: string;
  icon: string;
  label: string;
  badge?: number;
  // External link: when set, the sidebar opens this URL in a new tab instead of
  // switching the in-app page (legacy).
  href?: string;
  // Submenu: a group item renders an expandable list of children.
  children?: NavItem[];
  // Gate a child to ADMIN / SUPER_ADMIN only (e.g. Create Blog, Analytics).
  adminOnly?: boolean;
}

// ── Agent Management (Non-EPS agents) ──
export type AgentCategory = 'CASH' | 'BANK_TRANSFER' | 'CRYPTO';
export type AgentStatus = 'ACTIVE' | 'INACTIVE';

export interface Agent {
  id: number;
  agentId: string;              // system serial, e.g. AGT000001 (immutable)
  fullName: string;
  country: string;
  state: string;
  location: string;
  mobile?: string | null;
  mobileCode?: string | null;
  email?: string | null;
  currency: string;
  dateOfCreation?: string | null;   // IST YYYY-MM-DD
  reference?: string | null;
  payInFee: number;
  payOutFee: number;
  settlementFee: number;
  transactionCode: string;      // exactly 3 chars (immutable)
  // Reference-code prefix per leg — every reference number and transaction code this agent's
  // transactions get starts with the one matching the leg. Null only on agents that predate them.
  depositCode?: string | null;
  withdrawalCode?: string | null;
  settlementCode?: string | null;
  category: AgentCategory;
  notes?: string | null;
  riskAnalysis: boolean;
  sentForApproval: boolean;
  approvalStatus: string;       // NOT_REQUIRED | PENDING | APPROVED | REJECTED
  status: AgentStatus;
  createdBy?: string | null;
  createdAt?: string | null;    // UTC ISO (…Z) — render in IST
  updatedBy?: string | null;
  updatedAt?: string | null;
}

// ── Agent Accounts (Bank / UPI / QR / Crypto per agent) ──
export type AgentAccountType = 'BANK' | 'UPI' | 'QR' | 'CRYPTO';

export interface AgentAccount {
  id: number;
  accountRef: string;           // AAC000001 (immutable)
  agentMasterId: number;
  accountType: AgentAccountType;
  label?: string | null;
  currency: string;
  notes?: string | null;
  isDefault: boolean;
  status: AgentStatus;          // ACTIVE | INACTIVE
  keyDetail: string;            // masked identifier for list rows
  // Bank
  accountHolder?: string | null;
  accountNumber?: string | null;
  ifsc?: string | null;
  bankName?: string | null;
  branch?: string | null;
  // UPI
  upiId?: string | null;
  upiHolder?: string | null;
  // QR
  qrImage?: string | null;      // base64 data-URL
  qrLinkedRef?: string | null;
  // Crypto
  walletAddress?: string | null;
  cryptoNetwork?: string | null;
  cryptoAsset?: string | null;
  // Audit
  createdBy?: string | null;
  createdAt?: string | null;    // UTC ISO (…Z) — render in IST
  updatedBy?: string | null;
  updatedAt?: string | null;
}

// ── Agent Assignment (Phase 4: agent+account assigned to a transaction) ──
export interface AgentAssignmentCurrent {
  transactionRef: string;
  assigned: boolean;
  assignedAgentId?: number;
  assignedAgentAccountId?: number;
  agentId?: string | null;
  agentName?: string | null;
  accountRef?: string | null;
  accountType?: string | null;
  accountLabel?: string | null;
  accountDetail?: string | null;
  assignedBy?: string | null;
  assignedAt?: string | null;
}
export interface AgentAssignmentHistoryEntry {
  id: number;
  action: string;                 // ASSIGN | REASSIGN
  paymentMethod: string;
  agentId: string;
  agentName?: string | null;
  accountRef: string;
  accountType: string;
  prevAgentMasterId?: number | null;
  prevAgentAccountId?: number | null;
  assignedBy?: string | null;
  createdAt?: string | null;
}
export interface AgentAssignmentResult {
  current: AgentAssignmentCurrent;
  history: AgentAssignmentHistoryEntry[];
}

// ── Agent Dashboard (Phase 5 analytics) ──
export interface AgentDashboard {
  agents: { total: number; active: number; inactive: number };
  accounts: { total: number; active: number; inactive: number; byType: Record<string, number> };
  agentsByCountry: Array<{ label: string; count: number }>;
  agentsByCategory: Record<string, number>;
  assignments: {
    totalTransactions: number;
    unassignedTransactions: number;
    reassignments: number;
    byTxType: Record<string, number>;
    byChannel: Record<string, number>;
  };
  topAgents: Array<{ agentId: string; name: string; count: number }>;
  recent: Array<{
    id: number; action: string; txRef: string; txType: string;
    agentId: string; agentName?: string | null; accountRef: string; accountType: string;
    assignedBy?: string | null; createdAt?: string | null;
  }>;
  // Request counts, in place of the money. Present ONLY for an operator (Data Operator et al):
  // they are not authorised to see agent money, so the server omits every financial key from
  // their response rather than relying on the UI to hide it. Supervisors/Managers get the
  // financial trio below and no `counts`.
  counts?: { deposits: number; withdrawals: number; settlements: number };
  // Financial enhancement (cumulative, from completed assigned transactions).
  // Optional: absent from an operator's response — see `counts`.
  financial?: {
    openingBalance: number; totalDeposit: number; totalWithdrawal: number;
    totalCommission: number; netBalance: number; availableBalance: number;
  };
  agentFinancials?: AgentFinancialRow[];
  financeCharts?: {
    topDeposit: Array<{ label: string; value: number }>;
    topCommission: Array<{ label: string; value: number }>;
    depositByAgent: Array<{ label: string; value: number }>;
    withdrawalByAgent: Array<{ label: string; value: number }>;
    commissionTrend: {
      daily: Array<{ label: string; value: number }>;
      weekly: Array<{ label: string; value: number }>;
      monthly: Array<{ label: string; value: number }>;
    };
  };
}

export interface AgentFinancialRow {
  agentId: string; name: string; category: string;
  deposit: number; withdrawal: number; commission: number; availableBalance: number;
  pending: number; completed: number;
}

// ── Agent Transactions / Audit (Phase 6) ──
export interface AgentTxRow {
  id: string;
  ref: string;
  type: string;                 // DEPOSIT | WITHDRAWAL | SETTLEMENT
  typeFull: string;
  memberId?: string | null;
  memberName?: string | null;
  amount: number;
  status: string;
  assignedAgentId?: number | null;
  agentCode?: string | null;
  agentName?: string | null;
  accountId?: number | null;
  accountRef?: string | null;
  paymentMethod?: string | null;
  assignedBy?: string | null;
  assignedAt?: string | null;
  createdBy?: string | null;
  createdAt?: string | null;
  txDate?: string | null;
  txTime?: string | null;
}
export interface AgentAssignmentHistoryRow {
  id: number;
  action: string;
  txRef: string;
  txType: string;
  paymentMethod: string;
  prevAgentId?: string | null;
  prevAgentName?: string | null;
  newAgentId: string;
  newAgentName?: string | null;
  prevAccountRef?: string | null;
  newAccountRef: string;
  newAccountType: string;
  assignedBy?: string | null;
  createdAt?: string | null;
  note?: string | null;
}
export interface AgentAuditRow {
  id: number;
  user?: string | null;         // actual operator (login username)
  role?: string | null;         // merchant role (Supervisor/Manager/DEO/…)
  business?: string | null;
  action: string;
  entityType?: string | null;
  reference?: string | null;
  note?: string | null;
  createdAt?: string | null;
}

export interface Notification {
  id: number;
  icon: string;
  message: string;
  read: boolean;
  createdAt: string;
}

export interface BalanceSummary {
  // New financial-summary figures (single source of truth — backend compute_balance):
  totalAvailableBalance: number;      // Total Deposits − Total Withdrawals − Total Settlements
  available: number;                  // Available Balance = Total Available Balance − Deposit Commission − Pay-Out Fee
  availableBalance?: number;          // explicit alias of `available`
  depositCommission: number;          // pay-in fee on completed deposits
  withdrawalCommission: number;       // pay-out fee on completed withdrawals
  settlementCommission: number;       // pay-out fee on completed settlements
  totalCommission: number;            // Deposit + Withdrawal + Settlement commission
  payoutFee?: number;                 // withdrawalCommission + settlementCommission (Total Pay-Out Fee)
  spendableLimit?: number;            // guard — validation only, never displayed
  runningBalance?: number;            // RB (reserved by pending requests)
  maxSettleable?: number;
  maxWithdrawable?: number;           // spend limit net of the pay-out fee on a new withdrawal
  totalDeposit: number;
  payInFees: number;
  totalSettled: number;
  settlementFees?: number;
  totalWithdrawn: number;
  payOutFees: number;
  depositCount: number;
  withdrawalCount: number;
  settlementCount?: number;
  // Per type-group × status counts for the dashboard cards/charts (so the dashboard needn't
  // fetch the whole transaction list). e.g. statusCounts.deposit.ACCOUNT_REQUESTED.
  statusCounts?: {
    deposit?: Record<string, number>;
    withdrawal?: Record<string, number>;
    settlement?: Record<string, number>;
  };
  // Per-type × payment-method breakdown for the dashboard card sub-rows. `count` is all-status
  // (the "requests" cards); `amount` is COMPLETED-only (the financial figure). Method keys are the
  // raw stored values (BANK / UPI / CASH / CRYPTO / IMPS / NEFT / RTGS …); the UI buckets them.
  methodCounts?: {
    deposit?: Record<string, { count: number; amount: number }>;
    withdrawal?: Record<string, { count: number; amount: number }>;
    settlement?: Record<string, { count: number; amount: number }>;
  };
  // ── Crypto Balance module (demo-only; 0 on production) — a fully SEPARATE figure set,
  // never folded into totalDeposit/available/totalAvailableBalance above (backend compute_balance).
  cryptoDeposits?: number;
  cryptoWithdrawals?: number;
  cryptoBalance?: number;             // Crypto Wallet Balance = cryptoDeposits − cryptoWithdrawals
  availableCrypto?: number;           // Available Crypto Balance (same basis — no crypto fees tracked)
  cryptoDepositCount?: number;
  cryptoWithdrawalCount?: number;
  pendingCryptoCount?: number;        // Pending Crypto Requests card
}

export interface SystemLogEntry {
  id: number;
  actorId: number | null;
  actor: string;
  action: string;
  detail: string;
  createdAt: string;
}

export interface ChartDataPoint {
  day: string;
  deposit: number;
  withdrawal: number;
}

export interface RiskFactor {
  label: string;
  score: number;
  max: number;
  color: string;
}

export interface AIMessage {
  role: 'user' | 'assistant';
  content: string;
}

// API types
export interface LoginRequest {
  username: string;
  password: string;
}

export interface LoginResponse {
  access_token: string;
  token_type: string;
  user: User;
}

export interface OtpChallenge {
  otpRequired: boolean;
  otpToken: string;
  email: string;   // masked
  devOtp?: string; // present only in local dev (no SMTP configured)
}

export interface ApiError {
  detail: string;
}

export interface NewsPost {
  id: number;
  section: string;
  category: string;
  title: string;
  body: string;
  image?: string | null;
  author: string;
  published: boolean;
  featured: boolean;
  views: number;
  priority?: string;
  publishDate?: string | null;
  createdAt: string;
  updatedAt?: string | null;
}

export interface BlogCategory {
  id: number;
  name: string;
  slug?: string | null;
  description?: string | null;
  postCount?: number | null;
  createdAt?: string | null;
}

export interface BlogPost {
  id: number;
  title: string;
  slug?: string | null;
  categoryId?: number | null;
  category?: string | null;
  shortDescription?: string | null;
  coverImage?: string | null;
  content?: string;
  images?: string[];
  status: 'DRAFT' | 'PUBLISHED';
  author: string;
  authorId?: number | null;
  views: number;
  likes: number;
  shares: number;
  commentsCount: number;
  readMinutes?: number;
  tags?: string[];
  createdAt?: string | null;
  updatedAt?: string | null;
  publishedAt?: string | null;
}

export interface BlogStats {
  total: number;
  published: number;
  draft: number;
  totalViews: number;
  totalCategories: number;
  mostViewed?: { id: number; title: string; views: number } | null;
}

export interface BlogAnalytics {
  topViewed: Array<{ id: number; title: string; views: number; reads: number; avgReadTime: number }>;
  categoryPerformance: Array<{ category: string; views: number; posts: number }>;
  mostPopularCategory?: string | null;
  monthly: Array<{ month: string; key: string; published: number; views: number }>;
}

// ─── Reports module (merchant) ────────────────────────────────────────────────
export interface ReportWindow {
  count: number;
  totalAmount: number;
  deposits: number;
  withdrawals: number;
  settlements: number;
  depositCount: number;
  withdrawalCount: number;
  settlementCount: number;
}
export interface ReportMemberRow {
  rank?: number;
  memberId: string;
  memberName: string;
  count?: number;
  deposit?: number;
  withdrawal?: number;
  settlement?: number;
  total?: number;
}
export interface ReportLargest {
  memberId: string;
  memberName: string;
  amount: number;
  date: string;
  time: string;
}
export interface ReportRow {
  ref: string;
  memberId: string | null;
  member: string;
  business?: string | null;   // merchant business name (admin Reports — all-merchants view)
  type: 'deposit' | 'withdrawal' | 'settlement' | null;
  depositType?: string | null;
  amount: number;
  commission?: number | null;   // fee already applied by the workflow (amount × pay-in/pay-out rate)
  status: string;
  date: string;
  time: string;
  createdAt: string | null;
  completed: boolean;
  cancelReason?: string | null;
  paymentMethod?: string | null;
  approvedBy?: string | null;
  approverRole?: string | null;   // real role of the approver — never assume one from the type
  // The approving PERSON. supervisorName/managerName hold the merchant BUSINESS name and cannot
  // identify an individual; these can. See merchantApproverName().
  approverUsername?: string | null;
  approverFullName?: string | null;
  processedBy?: string | null;
  operator?: string | null;       // logged-in operator who performed (created) the transaction
  operatorRole?: string | null;   // that operator's role (e.g. DEPOSIT_OPERATOR)
  operatorId?: string | null;     // that operator's user/merchant code
  agentCode?: string | null;
  riskLevel?: string | null;
  availableBalance?: number | null;
}
export interface ReportData {
  cards: {
    totalTransactions: number;
    totalDeposits: number;
    totalWithdrawals: number;
    totalSettlements: number;
    totalDepositAmount: number;
    totalWithdrawalAmount: number;
    totalSettlementAmount: number;
    // New financial-summary figures (single source of truth — backend compute_balance):
    totalAvailableBalance: number;     // Total Deposits − Total Withdrawals − Total Settlements
    availableBalance: number;          // Available Balance = Total Available Balance − Deposit Commission − Pay-Out Fee
    depositCommission: number;
    withdrawalCommission: number;
    settlementCommission: number;
    totalCommission: number;           // Deposit + Withdrawal + Settlement commission
    payoutFee?: number;                // withdrawalCommission + settlementCommission
    totalTransactionAmount: number;
    activeMemberships: number;
    mostActiveMember: { memberId: string; memberName: string; count: number } | null;
    largestTransactionToday: { memberId: string; memberName: string; amount: number; type: string | null; date: string; time: string } | null;
  };
  windows: Record<'10m' | '20m' | '30m' | '1h' | 'today' | 'yesterday' | '7d' | '30d', ReportWindow>;
  memberAnalytics: {
    mostActive: ReportMemberRow[];
    largestDeposit: ReportMemberRow[];
    largestWithdrawal: ReportMemberRow[];
    largestSettlement: ReportMemberRow[];
    highestValue: ReportMemberRow[];
  };
  intelligence: {
    largestDepositEver: ReportLargest | null;
    largestWithdrawalEver: ReportLargest | null;
    largestSettlementEver: ReportLargest | null;
  };
  trends: {
    deposits: Array<{ date: string; amount: number }>;
    withdrawals: Array<{ date: string; amount: number }>;
    settlements: Array<{ date: string; amount: number }>;
    membershipGrowth: Array<{ date: string; count: number }>;
  };
  insights: string[];
  transactions: ReportRow[];
}

// ─── Risk Management module ───────────────────────────────────────────────────
export type RiskLevelStr = 'LOW' | 'MEDIUM' | 'HIGH' | 'CRITICAL';

export interface RiskMember {
  memberId: string;
  memberName: string;
  merchantName: string;
  riskLevel: RiskLevelStr;
  totalTransactions: number;
  totalVolume: number;
  lastActivity: string | null;
}
export interface RiskOverview {
  scope: 'MERCHANT' | 'ADMIN' | 'SUPER_ADMIN';
  members: RiskMember[];
  stats: { low: number; medium: number; high: number; critical: number };
  topMembers: RiskMember[];
  topMerchants?: Array<{ merchantName: string; members: number; volume: number }>;
}
export interface RiskTxnStat { count: number; total: number; largest: number; average: number }
export interface RiskProfile {
  profile: {
    memberId: string; memberName: string; merchantName: string;
    registrationDate: string | null; firstTransactionDate: string | null; lastTransactionDate: string | null;
    totalDeposits: number; totalWithdrawals: number; totalSettlements: number; totalVolume: number;
    riskLevel: RiskLevelStr;
  };
  txnIntel: { deposits: RiskTxnStat; withdrawals: RiskTxnStat; settlements: RiskTxnStat };
  relationships: {
    linkedAccounts: Array<{ accountHolder: string | null; accountNumber: string | null; bankName: string | null; ifsc: string | null; branch: string | null }>;
    linkedUpis: Array<{ upiId: string }>;
    repeatedSenders: Array<{ upiId: string; count: number }>;
    relatedMemberships: Array<{ memberId: string; via: string | null }>;
  };
  summary: { strengths: string[]; indicators: string[] };
  transactions: Array<{ ref: string; type: string | null; amount: number; status: string; date: string; time: string; createdAt: string | null }>;
}

// ─── Cyber Crime Complaint ────────────────────────────────────────────────────
export interface BankDetail {
  accountHolder: string | null;
  accountNumber: string | null;
  bankName: string | null;
  branch: string | null;
  ifsc: string | null;
  upiId: string | null;
}
export interface RiskMemberBanks {
  accounts: BankDetail[];
  upis: string[];
}
export interface ComplaintDoc { name: string; type: string; dataUrl: string; kind?: string }
export type ComplaintStatus = 'DRAFT' | 'OPEN' | 'UNDER_REVIEW' | 'ESCALATED' | 'COMPLAINT_FILED' | 'CLOSED' | 'SUBMITTED';
export type ComplaintPriority = 'LOW' | 'MEDIUM' | 'HIGH' | 'CRITICAL';
export interface ComplaintNote { author: string; role: string; text: string; at: string }
export interface Complaint {
  id: number;
  caseId: string;
  ref: string;
  memberId: string;
  memberName: string;
  merchantName: string;
  status: ComplaintStatus;
  priority: ComplaintPriority;
  riskLevel: string;
  assignedTo: string | null;
  assignedToId: number | null;
  accountHolder?: string | null;
  accountNumber?: string | null;
  bankName?: string | null;
  branch?: string | null;
  ifsc?: string | null;
  upiId?: string | null;
  description?: string;
  documents?: ComplaintDoc[];
  notes?: ComplaintNote[];
  resolutionNotes?: string | null;
  timeline?: ComplaintTimeline;
  createdBy: string;
  createdAt: string | null;
  updatedAt?: string | null;
  submittedAt: string | null;
  closedAt: string | null;
}
export interface ComplaintTimeline {
  openedAt: string | null; openedBy?: string | null;
  underReviewAt: string | null; underReviewBy?: string | null;
  escalatedAt: string | null; escalatedBy?: string | null;
  complaintFiledAt: string | null; complaintFiledBy?: string | null;
  closedAt: string | null; closedBy?: string | null;
}
export interface ComplaintList {
  scope: 'MERCHANT' | 'ADMIN' | 'SUPER_ADMIN';
  complaints: Complaint[];
  statuses: ComplaintStatus[];
  priorities: ComplaintPriority[];
}

// ── Active Users (real-time presence) ──
export interface ActiveUserRow {
  id: number;
  name: string;
  username: string;
  merchant?: string | null;
  role: string;
  merchantRole?: string | null;
  phone?: string | null;
  email?: string | null;
  avatar?: string | null;
  country?: string | null;
  status: 'online' | 'offline' | 'busy' | 'break';
  // Support members carry a manual availability shown while online (Available/Busy/On-Break).
  availability?: 'AVAILABLE' | 'BUSY' | 'ON_BREAK' | null;
  supportCode?: string | null;
  loginTime?: string | null;
  lastActivity?: string | null;
  lastSeen?: string | null;
  logoutTime?: string | null;
  sessionDuration?: number | null;   // seconds
  ip?: string | null;
  device?: string | null;
  browser?: string | null;
  os?: string | null;
}
export interface ActiveMerchantRow {
  name: string; online: number; offline: number; total: number; status: string;
}
export interface ActiveUsersData {
  summary: { online: number; offline: number; totalLoggedIn: number; totalRegistered: number };
  merchants: ActiveMerchantRow[];
  users: ActiveUserRow[];
}

// ── Support Management ──
export type SupportAvailability = 'AVAILABLE' | 'BUSY' | 'ON_BREAK';
export type SupportStatus = 'available' | 'online' | 'busy' | 'break' | 'offline';

export interface SupportAssignedMerchant { id: number; name: string; }

export interface SupportMemberRow {
  id: number;
  supportCode?: string | null;
  fullName: string;
  username: string;
  email: string;
  phone?: string | null;
  avatar?: string | null;
  department?: string | null;
  shift?: string | null;
  status: SupportStatus;
  availability: SupportAvailability;
  active: boolean;
  assignedMerchants?: SupportAssignedMerchant[];   // legacy; no longer populated
  assignedMerchantCount?: number;                  // legacy; no longer populated
  activeConversations?: number;                    // OPEN conversations owned by this member
  maxConversations?: number;                       // configured workload limit
  loginTime?: string | null;
  lastActivity?: string | null;
  lastSeen?: string | null;
  logoutTime?: string | null;
  currentSession: boolean;
  sessionDuration?: number | null;
  ip?: string | null;
  device?: string | null;
  browser?: string | null;
  os?: string | null;
  createdAt?: string | null;
  created?: string | null;
  createdBy?: number | null;
}
export interface SupportMembersData {
  summary: {
    members: number; available: number; busy: number; onBreak: number; offline: number;
    activeConversations: number; waitingCustomers: number; queueLength: number;
    avgResponseSeconds: number | null; maxActiveConversations: number; strategy: string;
  };
  members: SupportMemberRow[];
}
export interface AssignableMerchant { id: number; name: string; merchantCode?: string | null; username?: string; }
export interface SupportConversationRow {
  id: number;
  customerId: number;
  customerName?: string | null;
  customerCode?: string | null;
  supportId?: number | null;
  supportName?: string | null;
  status: 'OPEN' | 'CLOSED' | 'QUEUED';
  queued: boolean;
  createdAt: string;
  assignedAt?: string | null;
  lastMessage?: string | null;
  lastAt?: string | null;
}
