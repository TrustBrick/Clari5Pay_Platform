"""Deposit-type vocabulary shared by the deposit features.

**On production this module is the CONSTANTS ONLY — there is no allocation engine here.**

On demo the same module also holds the automated deposit-allocation engine, which picks a
receiving account for a request and reserves capacity against it. That engine is deliberately NOT
on production: it was rolled back on 2026-09-09 and has not been re-approved.

What lives here is the vocabulary those features and the CDM features share — which transaction
types count as a deposit, which deposit types are paid into a managed bank account, which statuses
release a reservation, and the IST business date the daily ceilings reset on. CDM capacity
(`cdm_capacity.py`) and the account-details image service import these names, so the module keeps
its demo name and its symbol names: a later port of the engine itself extends this file rather
than moving anything.

Importing an allocation FUNCTION from here on production fails loudly with an ImportError, which
is the intended behaviour — there is nothing to call.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from typing import Optional

from app.models.models import TxStatus, TxType

IST = timezone(timedelta(hours=5, minutes=30))

# A reservation is released when the request can no longer consume it.
RELEASED_STATUSES = (TxStatus.REJECTED, TxStatus.SA_REJECTED, TxStatus.CANCELLED)

DEPOSIT_TYPES = (TxType.DEPOSIT, TxType.DEPOSIT_REQUEST)

# Deposit types paid into a managed bank account. CASH and CRYPTO carry their own member-supplied
# proof and skip the account hop; the card types are paid through a payment-gateway link the Admin
# submits, not an account. CDM is cash into a machine and has its own ceiling, so it is not here.
ALLOCATABLE_DEPOSIT_TYPES = ("UPI", "BANK", "IMPS", "NEFT", "RTGS")


def ist_today(now: Optional[datetime] = None) -> date:
    """The current business date in IST — the boundary the daily limits reset on."""
    return (now or datetime.now(IST)).astimezone(IST).date()
