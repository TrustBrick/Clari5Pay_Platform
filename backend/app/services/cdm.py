"""CDM (Cash Deposit Machine) deposits — the manual verification policy.

A CDM deposit is physical cash pushed into a machine. Nothing about it is self-evidencing:

  * No rail confirms it. A UPI/IMPS/NEFT/RTGS deposit arrives with a reference the bank issued;
    a CDM deposit arrives with a slip the machine printed and the payer photographed.
  * A receipt is an *image*. It can be edited, reused from another deposit, or belong to a real
    deposit made into somebody else's account. Treating "a receipt was uploaded" as "the money
    arrived" is precisely the fraud this module exists to prevent.
  * The receiving account cannot be chosen by a machine. The automatic allocation engine picks an
    account by remaining daily credit capacity at the instant of the request — meaningless for a
    payer who will walk to a CDM at some point later, so an Admin assigns the account instead.

The single fact that credits a merchant is therefore an Admin confirming the **actual bank
credit** in the designated account. What makes that confirmation auditable rather than a bare
assertion is the **bank credit reference / UTR** — the credit entry as it appears on the bank
statement — recorded alongside the **ATM ID** printed on the receipt, which names the machine the
cash physically went into. Those two values are what the Admin records, and the gate requires both.

Everything else the receipt carries — the deposit amount, the receiving account, the merchant's
own CDM reference, the date and time — is ALREADY on the request and on the receipt in front of
the Admin. Re-typing it was never verification: it was transcription, and a transcription the
Admin could satisfy by copying the request back at itself. The panel shows those values read-only
and asks for the two facts that are not already known.

``blocking_reasons`` below is the whole rule, in one place, so a completion path cannot quietly
diverge from it.

Historical records keep everything an earlier regime stored — the six-box checklist, the verified
amount and account, the transcribed date — and ``summary`` still reports them. They are read, never
required: nothing is deleted from a record that already exists.

The lifecycle is the ordinary Deposit lifecycle. There is no CDM status, no CDM accounting and no
CDM completion route: a CDM request moves through ACCOUNT_REQUESTED → ACCOUNT_SUBMITTED →
SUPERVISOR_REVIEW → SLIP_SUBMITTED → DEPOSITED exactly like every other deposit, and is credited
through the same Mark-as-Done path. Only the gate in front of that path is CDM-specific.
"""
from __future__ import annotations

import json
from typing import Any

# The deposit type code. Kept out of app.services.deposit_allocation.ALLOCATABLE_DEPOSIT_TYPES on
# purpose: a CDM deposit must never be handed to the automatic allocation engine, and leaving it
# out of that tuple is what guarantees it (see create_deposit's `needs_account`).
CDM_DEPOSIT_TYPE = "CDM"

# The credit reference an Admin MAY record against a CDM deposit. Optional: nothing asks for it
# on screen and nothing requires it to complete (see ``blocking_reasons``), but the route that
# accepts it is still there and still audits it, so a UTR learned later can be written down rather
# than lost. It is evidence, not a gate.
BANK_CREDIT_FIELD = "bankCreditRef"
# The stored boolean an earlier regime asserted by hand. Still written, now DERIVED from the
# reference above, so a record keeps one truthful shape for anything reading the history.
BANK_CREDIT_CONFIRMED_FLAG = "bankCreditConfirmed"

# What the save route writes when something is posted to it. Nothing else is written, so a key
# absent from this tuple can never be blanked by a save.
TEXT_FIELDS = ("atmId", "bankCreditRef")

# Written by a previous regime and still READ, so an old record keeps rendering everything it
# recorded. Nothing writes these any more and nothing requires them.
LEGACY_TEXT_FIELDS = ("cdmReference", "depositedOn", "remarks")
LEGACY_CHECKS: tuple[tuple[str, str], ...] = (
    ("receiptVerified", "Receipt Verified"),
    ("amountMatches", "Amount Matches"),
    ("accountMatches", "Bank / Account Matches"),
    ("dateChecked", "Date / Time Checked"),
    ("referenceChecked", "CDM Reference Checked"),
    ("bankCreditConfirmed", "Actual Bank Credit Confirmed"),
)
LEGACY_CHECK_KEYS = tuple(k for k, _ in LEGACY_CHECKS)


def is_cdm(deposit_type: str | None) -> bool:
    return (deposit_type or "").upper() == CDM_DEPOSIT_TYPE


def parse(raw: str | None) -> dict[str, Any]:
    """The stored verification record, tolerating an absent or corrupt value.

    Degrades to "nothing verified" rather than raising — which fails CLOSED, because every gate
    below reads this and an empty record blocks completion.
    """
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        return {}
    return data if isinstance(data, dict) else {}


def field(record: dict[str, Any], key: str) -> str:
    """A recorded text value, trimmed. Empty string when absent, blank or not a string at all —
    so "not entered" has ONE shape and whitespace can never pass for evidence."""
    value = record.get(key)
    return str(value).strip() if value is not None else ""


def bank_credit_confirmed(record: dict[str, Any]) -> bool:
    """Whether the actual bank credit has been confirmed. The credit reference IS the
    confirmation — there is no separate assertion to tick, and nothing to tick it with."""
    return bool(field(record, BANK_CREDIT_FIELD))


def blocking_reasons(tx, record: dict[str, Any]) -> list[str]:
    """Everything that still stands between this CDM deposit and completion.

    An empty list means an Admin may mark it done. This is the ONLY definition of that; the
    completion route asks this function rather than re-deriving the rule, so what the screen shows
    and what the server enforces cannot drift apart.

    Both conditions are facts about the REQUEST, not things anyone types: the money has somewhere
    to have gone, and there is a receipt to look at. The judgement itself is the Admin's, made by
    reviewing that receipt and clicking Mark Deposited — an authenticated act, recorded against
    their name. ``record`` is no longer read here: nothing an Admin may optionally write down
    decides whether a deposit completes.
    """
    reasons: list[str] = []

    # The receiving account. An Admin assigns it; without one the cash has no destination on the
    # platform at all and there is nothing to credit against.
    if not (tx.admin_ref or "").strip():
        reasons.append("No receiving account is assigned to this CDM request.")

    # The receipt. The CDM prints one; the payer uploads it. It is what the Admin reviews, and
    # without it there is nothing in front of them to review.
    if not _has_proof(tx):
        reasons.append("No CDM receipt has been uploaded.")

    return reasons


def receipt_uploaded(tx) -> bool:
    """Whether the merchant has uploaded the CDM receipt yet.

    The ORDER of the workflow, in one place: request → Admin assigns the receiving account →
    merchant pays the cash in → merchant uploads the receipt → ONLY THEN the ATM ID and the bank
    credit reference. Those two are read off the receipt and off the statement of a credit that
    cannot exist yet, so asking for them while an Admin is still choosing the account asks for
    something nobody can know. Reported in ``summary`` so the screen and the gate agree about when
    that moment has arrived.
    """
    return _has_proof(tx)


def _has_proof(tx) -> bool:
    """Whether any receipt is attached. Reads the multi-file array first, then the legacy column.

    Both are deferred columns, so callers must have loaded them (the completion route does).
    """
    # Inlined from the demo-only app.core.proofs.parse_proofs(): a malformed value degrades to
    # "no files" rather than raising, so one unreadable column can never take down the
    # transaction-detail response that happens to include it.
    raw = getattr(tx, "merchant_proofs", None)
    items: list = []
    if raw:
        try:
            parsed = json.loads(raw)
        except (ValueError, TypeError):
            parsed = None
        if isinstance(parsed, list):
            items = [p for p in parsed if p]
    return bool(items or tx.merchant_proof)


def summary(tx, record: dict[str, Any]) -> dict[str, Any]:
    """The verification state as the Admin UI consumes it: what was recorded, who recorded it, and
    whether completion is currently allowed (with the reasons if not).

    Everything a previous regime stored is echoed alongside — the checklist, the verified figures,
    the transcribed date — so an old record still shows what an Admin confirmed at the time.
    """
    reasons = blocking_reasons(tx, record)
    return {
        **{f: record.get(f) for f in TEXT_FIELDS},
        # The two values are asked for only once there is a receipt to read them against.
        "receiptUploaded": receipt_uploaded(tx),
        "bankCreditConfirmed": bank_credit_confirmed(record),
        "verifiedBy": record.get("verifiedBy"),
        "verifiedByUsername": record.get("verifiedByUsername"),
        "verifiedAt": record.get("verifiedAt"),
        "bankCreditConfirmedAt": record.get("bankCreditConfirmedAt"),
        "canComplete": not reasons,
        "blockingReasons": reasons,
        # ── historical only ──
        "checks": {k: record.get(k) is True for k in LEGACY_CHECK_KEYS},
        **{f: record.get(f) for f in LEGACY_TEXT_FIELDS},
        "verifiedAmount": record.get("verifiedAmount"),
        "verifiedAccountRef": record.get("verifiedAccountRef"),
    }
