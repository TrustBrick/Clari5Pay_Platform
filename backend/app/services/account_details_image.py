"""Account Details Images — the image an Admin uploads ONCE against a managed receiving account.

Admin → Account Management → Bank Account → Account Details Image. Upload, view, replace, remove.
One image per account, keyed by that account's own reference, so an image can only ever belong to
one exact account: there is no matching by bank name, IFSC, account type or merchant.

SCOPE — this module is the Account Management side ONLY. It deliberately contains no notion of a
transaction: nothing here reads, writes or resolves a deposit, and no merchant-facing payload
calls it. Configuring an image changes nothing about how a deposit is allocated, what a merchant
is shown, or what any existing screen does today. It is storage and administration, and that is
all.

Security properties worth keeping:

  * **Admin-only.** Every route that reaches these functions sits behind ``get_current_admin``.
    There is no merchant-reachable path to an account image.
  * **Exact account identity.** ``account_ref`` is a unique FK to ``account_master``; an upload to
    an unknown account is a 404 before anything is stored, and one account's row can never serve
    another's image.
  * **Real image bytes only.** ``validate_image_content`` enforces the MIME whitelist and the 5 MB
    cap, then checks the decoded bytes actually ARE that image type, and refuses anything that is
    not a base64 data URL. That last rule matters: a ``storage://`` reference is later presigned,
    so accepting one from a request would let a caller point an account at any object in the
    bucket.
  * **Private objects.** Bytes go through the platform's existing object storage, which stores
    private objects and hands out short-lived presigned URLs on read. No public URL is created.
"""
from __future__ import annotations

import hashlib
from datetime import datetime
from typing import Optional

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import storage
from app.core.uploads import validate_image_content
from app.models.models import AccountDetailsImage

# The object-storage "field" segment these files are stored under. A storage key, not a label.
STORAGE_FIELD = "account_payment_image"
LABEL = "account details image"


def _store(value: str) -> str:
    """Hand the validated image to object storage and return what the column should hold.

    With STORAGE_BACKEND unset/"db" this returns the data URL untouched. With "s3" the bytes are
    uploaded and a ``storage://<key>`` reference comes back. A storage failure becomes a 503 rather
    than a silent fallback to writing base64 — the fallback would quietly reintroduce row bloat and
    the operator would have no signal that it happened.
    """
    try:
        stored, _ = storage.store_value(value, field=STORAGE_FIELD)
        return stored
    except storage.StorageError as exc:
        raise HTTPException(status_code=503,
                            detail=f"Could not store the uploaded file: {exc}") from exc


async def get(db: AsyncSession, account_ref: str) -> Optional[AccountDetailsImage]:
    """The image row configured for one account, or None."""
    return (await db.execute(
        select(AccountDetailsImage).where(AccountDetailsImage.account_ref == account_ref)
    )).scalar_one_or_none()


async def refs_with_image(db: AsyncSession) -> set[str]:
    """Every account reference that currently has an image — one light query, no image bytes."""
    return set((await db.execute(select(AccountDetailsImage.account_ref))).scalars().all())


async def put(db: AsyncSession, account_ref: str, data_url: str, *, uploaded_by: str | None
              ) -> tuple[AccountDetailsImage, Optional[str]]:
    """Validate, store and set (or REPLACE) the account's image.

    Returns ``(row, previous_sha256)`` — the previous digest is None on a first upload, and is what
    the audit trail records so a replacement is traceable. One row per account: a replacement
    updates that row, it never adds a second image.

    Validation runs BEFORE anything is written or uploaded, so a rejected replacement leaves the
    account's existing image exactly as it was.
    """
    value, content_type, raw = validate_image_content(data_url, label=LABEL)
    stored = _store(value)
    digest = hashlib.sha256(raw).hexdigest()
    row = await get(db, account_ref)
    previous = row.sha256 if row else None
    if row is None:
        row = AccountDetailsImage(account_ref=account_ref)
        db.add(row)
    row.image = stored
    row.content_type = content_type
    row.size_bytes = len(raw)
    row.sha256 = digest
    row.uploaded_at = datetime.utcnow()
    row.uploaded_by = uploaded_by
    await db.flush()
    return row, previous


async def remove(db: AsyncSession, account_ref: str) -> Optional[str]:
    """Remove the account's image. Returns the removed digest, or None when there was none.

    The account itself is untouched — no field of ``account_master`` is read or written here.
    """
    row = await get(db, account_ref)
    if row is None:
        return None
    digest = row.sha256
    await db.delete(row)
    await db.flush()
    return digest


def serialize(row: Optional[AccountDetailsImage], account_ref: str) -> dict:
    """The Admin-facing description of an account's image (image resolved for display)."""
    if row is None:
        return {"referenceNumber": account_ref, "hasImage": False, "image": None,
                "contentType": None, "sizeBytes": None, "uploadedAt": None, "uploadedBy": None}
    return {
        "referenceNumber": account_ref,
        "hasImage": True,
        # A presigned URL (object storage) or the data URL itself; None only when a stored object
        # cannot currently be signed, which hasImage=True still makes visible.
        "image": storage.resolve_value(row.image),
        "contentType": row.content_type,
        "sizeBytes": row.size_bytes,
        "uploadedAt": row.uploaded_at.isoformat() + "Z" if row.uploaded_at else None,
        "uploadedBy": row.uploaded_by,
    }
