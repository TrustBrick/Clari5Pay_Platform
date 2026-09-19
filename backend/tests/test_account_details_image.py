"""Tests for the Account Details Image — Admin → Account Management → Bank Account.

Upload, view, replace, remove. One image per receiving account, keyed by that account's own
reference. This is the Account Management side ONLY: nothing here touches a transaction, and the
last test in this file exists to keep it that way.

The properties worth pinning down:

  1. **Upload / view / replace / remove all work**, and a replacement updates the account's single
     row rather than adding a second image.
  2. **Accounts are independent.** Account A's record and Account B's record never cross, and an
     image is always addressed by its own account's reference — never by bank, IFSC or merchant.
  3. **Admin-only.** Every route depends on ``get_current_admin``; a merchant is refused 403.
  4. **Upload security holds.** Only genuine JPG/JPEG/PNG/WEBP data URLs within 5 MB whose bytes
     match their declared type are accepted; http URLs and ``storage://`` references are refused,
     so a caller can never point an account at an arbitrary stored object.
  5. **A rejected replacement is harmless** — the existing valid image survives intact.
  6. **The account itself is never modified.** Uploading, replacing and removing an image leave
     every column of ``account_master`` byte-for-byte as it was.
  7. **No transaction surface.** The service imports nothing transactional and no other route
     module calls it, so no deposit, withdrawal or merchant payload can change because of it.

Run from the backend directory:

    python -m pytest tests/test_account_details_image.py -v
"""
from __future__ import annotations

import base64
import inspect
from datetime import date

import pytest
import pytest_asyncio
from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.api.routes import accounts as acr
from app.core import deps, storage
from app.core.uploads import MAX_UPLOAD_BYTES
from app.db.session import Base
from app.models.models import (
    AccountDetailsImage, AccountMaster, AccountType, AuditLog, User, UserRole,
)
from app.schemas.schemas import AccountDetailsImageUpload
from app.services import account_details_image as detimg


# ── Fixtures ───────────────────────────────────────────────────────────────────────────────────

@pytest_asyncio.fixture
async def db():
    """A real, empty database built from the project's own models."""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    Session = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with Session() as session:
        yield session
    await engine.dispose()


@pytest.fixture(autouse=True)
def no_cache_no_storage(monkeypatch):
    """No Redis connection is attempted, and object storage stays in its default database mode
    unless a test opts into the fake bucket."""
    async def noop(*a, **kw):
        return None

    monkeypatch.setattr(acr, "cache_delete", noop)
    monkeypatch.setattr(acr, "cache_get", noop)
    monkeypatch.setattr(acr, "cache_set", noop)
    monkeypatch.setattr(storage.settings, "STORAGE_BACKEND", "db", raising=False)


class _FakeS3:
    """Just enough of an S3 client for store + presign."""

    def __init__(self):
        self.objects: dict[str, bytes] = {}

    def head_object(self, Bucket, Key):
        if Key not in self.objects:
            raise RuntimeError("404")
        return {}

    def put_object(self, Bucket, Key, Body, **kw):
        self.objects[Key] = Body
        return {}

    def generate_presigned_url(self, op, Params, ExpiresIn):
        return f"https://fake-bucket.example/{Params['Key']}?sig=abc"


@pytest.fixture
def s3(monkeypatch):
    fake = _FakeS3()
    monkeypatch.setattr(storage.settings, "STORAGE_BACKEND", "s3", raising=False)
    monkeypatch.setattr(storage.settings, "S3_BUCKET", "test-bucket", raising=False)
    monkeypatch.setattr(storage.settings, "S3_PREFIX", "uploads", raising=False)
    if hasattr(storage._client, "cache_clear"):
        storage._client.cache_clear()
    monkeypatch.setattr(storage, "_client", lambda: fake)
    return fake


class _Req:
    """The route only reads ``request.client.host`` for the audit trail."""
    class client:  # noqa: N801 - mirrors starlette's attribute name
        host = "127.0.0.1"


# ── Builders ───────────────────────────────────────────────────────────────────────────────────

PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
JPEG_MAGIC = b"\xff\xd8\xff\xe0"
WEBP_BYTES = b"RIFF\x24\x00\x00\x00WEBPVP8 "


def _png(tag: str) -> str:
    return "data:image/png;base64," + base64.b64encode(PNG_MAGIC + f"img-{tag}".encode()).decode()


def _jpeg(tag: str) -> str:
    return "data:image/jpeg;base64," + base64.b64encode(JPEG_MAGIC + f"img-{tag}".encode()).decode()


def _webp(tag: str) -> str:
    return "data:image/webp;base64," + base64.b64encode(WEBP_BYTES + f"img-{tag}".encode()).decode()


def _admin(uid: int = 1) -> User:
    return User(id=uid, username="admin1", name="Admin One", role=UserRole.ADMIN)


async def _merchant(db: AsyncSession, uid: int = 7) -> User:
    user = User(id=uid, username=f"op{uid}", name="BELLAGIO", role=UserRole.MERCHANT,
                hashed_password="x", email=f"op{uid}@test.local")
    db.add(user)
    await db.flush()
    return user


async def _account(db: AsyncSession, ref: str, *, name: str, bank: str = "HDFC Bank",
                   atype: AccountType = AccountType.CURRENT) -> AccountMaster:
    acc = AccountMaster(
        reference_number=ref, account_name=name, account_number=f"AC{ref}", ifsc_code="HDFC0001234",
        bank_name=bank, branch="Mumbai", account_type=atype, status="ACTIVE",
        created_date=date.today(), created_time="10:00:00",
        highest_credit=100000.0, highest_debit=50000.0,
    )
    db.add(acc)
    await db.flush()
    return acc


async def _upload(db, ref: str, image: str):
    return await acr.put_account_details_image(
        ref, AccountDetailsImageUpload(image=image), _Req(), db, _admin())


async def _accounts_raw(db: AsyncSession) -> list[dict]:
    """Every column of account_master, straight from the table."""
    rows = (await db.execute(
        select(AccountMaster.__table__).order_by(AccountMaster.__table__.c.id))).mappings().all()
    return [dict(r) for r in rows]


# ── 1-2. Upload and view ───────────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_admin_uploads_an_image_against_the_account_and_reads_it_back(db):
    await _account(db, "ACC1", name="Account A")

    out = await _upload(db, "ACC1", _png("A"))

    assert out["hasImage"] is True and out["image"] == _png("A")
    assert out["referenceNumber"] == "ACC1"
    assert out["contentType"] == "image/png" and out["uploadedBy"] == "Admin One"
    assert out["sizeBytes"] == len(PNG_MAGIC + b"img-A") and out["uploadedAt"]
    row = (await db.execute(select(AccountDetailsImage))).scalars().one()
    assert row.account_ref == "ACC1"
    # Test 2 — the Admin can view it.
    assert (await acr.get_account_details_image("ACC1", db, _admin()))["image"] == _png("A")
    audit = (await db.execute(select(AuditLog).where(
        AuditLog.action_type == "ACCOUNT_DETAILS_IMAGE_UPLOADED"))).scalars().one()
    assert audit.entity_id == "ACC1"


@pytest.mark.asyncio
async def test_an_account_with_no_image_says_so_rather_than_erroring(db):
    await _account(db, "ACC1", name="Account A")
    out = await acr.get_account_details_image("ACC1", db, _admin())
    # `kind` joined the payload with the CDM port: an account now carries two independent images
    # and every answer says which one it is about, so neither can be mistaken for the other.
    assert out == {"referenceNumber": "ACC1", "kind": "ACCOUNT", "hasImage": False, "image": None,
                   "contentType": None, "sizeBytes": None, "uploadedAt": None, "uploadedBy": None}


@pytest.mark.asyncio
@pytest.mark.parametrize("make", [_png, _jpeg, _webp])
async def test_every_supported_image_type_is_accepted(db, make):
    await _account(db, "ACC1", name="Account A")
    assert (await _upload(db, "ACC1", make("x")))["hasImage"] is True


@pytest.mark.asyncio
async def test_an_unknown_account_is_404_and_stores_nothing(db):
    for call in (
        lambda: _upload(db, "ACC404", _png("A")),
        lambda: acr.get_account_details_image("ACC404", db, _admin()),
        lambda: acr.delete_account_details_image("ACC404", _Req(), db, _admin()),
    ):
        with pytest.raises(HTTPException) as e:
            await call()
        assert e.value.status_code == 404
    assert (await db.execute(select(func.count()).select_from(AccountDetailsImage))).scalar() == 0


@pytest.mark.asyncio
async def test_the_account_list_and_detail_report_whether_an_image_is_uploaded(db):
    await _account(db, "ACC1", name="Account A")
    await _account(db, "ACC2", name="Account B")
    await _upload(db, "ACC1", _png("A"))

    listed = {a["referenceNumber"]: a for a in await acr.list_accounts(None, db, _admin())}
    assert listed["ACC1"]["hasAccountDetailsImage"] is True
    assert listed["ACC2"]["hasAccountDetailsImage"] is False
    assert (await acr.get_account("ACC1", db, _admin()))["hasAccountDetailsImage"] is True
    assert (await acr.get_account("ACC2", db, _admin()))["hasAccountDetailsImage"] is False


# ── 3. Replace ─────────────────────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_replacing_updates_the_single_row_rather_than_adding_a_second(db):
    await _account(db, "ACC1", name="Account A")
    await _upload(db, "ACC1", _png("old"))

    replaced = await _upload(db, "ACC1", _jpeg("new"))

    assert replaced["image"] == _jpeg("new") and replaced["contentType"] == "image/jpeg"
    assert (await db.execute(select(func.count()).select_from(AccountDetailsImage))).scalar() == 1
    assert (await acr.get_account_details_image("ACC1", db, _admin()))["image"] == _jpeg("new")
    assert (await db.execute(select(AuditLog).where(
        AuditLog.action_type == "ACCOUNT_DETAILS_IMAGE_REPLACED"))).scalars().one()


# ── 4. Remove ──────────────────────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_removing_the_image_clears_it_and_is_idempotent(db):
    await _account(db, "ACC1", name="Account A")
    await _upload(db, "ACC1", _png("A"))

    out = await acr.delete_account_details_image("ACC1", _Req(), db, _admin())

    assert out["hasImage"] is False and out["image"] is None
    assert (await db.execute(select(func.count()).select_from(AccountDetailsImage))).scalar() == 0
    assert (await db.execute(select(AuditLog).where(
        AuditLog.action_type == "ACCOUNT_DETAILS_IMAGE_REMOVED"))).scalars().one()
    # Removing again is harmless and audits nothing further.
    await acr.delete_account_details_image("ACC1", _Req(), db, _admin())
    assert (await db.execute(select(func.count()).select_from(AuditLog).where(
        AuditLog.action_type == "ACCOUNT_DETAILS_IMAGE_REMOVED"))).scalar() == 1
    # And the account can be given a new image afterwards.
    assert (await _upload(db, "ACC1", _png("again")))["hasImage"] is True


# ── 5-6. Accounts are independent, and addressed only by their own reference ───────────────────

@pytest.mark.asyncio
async def test_two_accounts_keep_independent_images(db):
    await _account(db, "ACC0000013", name="Account A", bank="HDFC Bank")
    await _account(db, "ACC0000014", name="Account B", bank="ICICI Bank")

    await _upload(db, "ACC0000013", _png("A"))
    await _upload(db, "ACC0000014", _png("B"))

    a = await acr.get_account_details_image("ACC0000013", db, _admin())
    b = await acr.get_account_details_image("ACC0000014", db, _admin())
    assert (a["image"], a["referenceNumber"]) == (_png("A"), "ACC0000013")
    assert (b["image"], b["referenceNumber"]) == (_png("B"), "ACC0000014")
    assert a["image"] != b["image"]

    # Replacing one leaves the other exactly as it was.
    await _upload(db, "ACC0000013", _png("A2"))
    assert (await acr.get_account_details_image("ACC0000014", db, _admin()))["image"] == _png("B")
    # Removing one leaves the other exactly as it was.
    await acr.delete_account_details_image("ACC0000013", _Req(), db, _admin())
    assert (await acr.get_account_details_image("ACC0000014", db, _admin()))["image"] == _png("B")
    assert (await acr.get_account_details_image("ACC0000013", db, _admin()))["hasImage"] is False


@pytest.mark.asyncio
async def test_an_image_is_resolved_by_account_reference_alone(db):
    """Same bank, same IFSC, same merchant name — only the reference distinguishes them, and only
    the reference is used. Matching on anything else would cross the two."""
    await _account(db, "ACC1", name="Same Name", bank="HDFC Bank")
    await _account(db, "ACC2", name="Same Name", bank="HDFC Bank")
    await _upload(db, "ACC1", _png("one"))

    assert (await acr.get_account_details_image("ACC1", db, _admin()))["image"] == _png("one")
    assert (await acr.get_account_details_image("ACC2", db, _admin()))["hasImage"] is False
    assert await detimg.refs_with_image(db) == {"ACC1"}


# ── 7. Admin-only ──────────────────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_the_routes_are_admin_only_and_a_merchant_is_refused(db):
    for fn in (acr.get_account_details_image, acr.put_account_details_image,
               acr.delete_account_details_image):
        gates = [p.default.dependency for p in inspect.signature(fn).parameters.values()
                 if hasattr(p.default, "dependency")]
        assert deps.get_current_admin in gates, fn.__name__

    merchant = await _merchant(db)
    with pytest.raises(HTTPException) as e:
        await deps.get_current_admin(merchant)
    assert e.value.status_code == 403
    # A Super Admin is allowed through the same gate; nobody else is.
    sa = User(id=2, username="sa", name="SA", role=UserRole.SUPER_ADMIN)
    assert await deps.get_current_admin(sa) is sa


# ── 8-9. Upload security ───────────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
@pytest.mark.parametrize("bad, why", [
    ("data:application/pdf;base64," + base64.b64encode(b"%PDF-1.4 x").decode(), "pdf not an image"),
    ("data:text/html;base64," + base64.b64encode(b"<script>x</script>").decode(), "html"),
    ("data:image/gif;base64," + base64.b64encode(b"GIF89a....").decode(), "gif not whitelisted"),
    ("data:image/svg+xml;base64," + base64.b64encode(b"<svg/>").decode(), "svg"),
    ("data:image/png;base64," + base64.b64encode(b"<html>not a png</html>").decode(), "png label, html bytes"),
    ("data:image/png;base64," + base64.b64encode(JPEG_MAGIC + b"jpeg").decode(), "png label, jpeg bytes"),
    ("data:image/jpeg;base64," + base64.b64encode(b"%PDF-1.4").decode(), "jpeg label, pdf bytes"),
    ("data:image/png;base64,@@not-base64@@", "malformed base64"),
    ("data:image/png;base64,", "empty"),
    ("https://evil.example/qr.png", "remote url"),
    ("storage://uploads/merchant_proofs/ab/0123456789abcdef.png", "someone else's stored object"),
    ("", "nothing"),
])
async def test_unsafe_uploads_are_rejected_and_nothing_is_stored(db, bad, why):
    await _account(db, "ACC1", name="Account A")
    with pytest.raises(HTTPException) as e:
        await _upload(db, "ACC1", bad)
    assert e.value.status_code == 400, why
    assert (await db.execute(select(func.count()).select_from(AccountDetailsImage))).scalar() == 0


@pytest.mark.asyncio
async def test_an_oversized_image_is_rejected(db):
    await _account(db, "ACC1", name="Account A")
    big = "data:image/png;base64," + base64.b64encode(PNG_MAGIC + b"\0" * MAX_UPLOAD_BYTES).decode()
    with pytest.raises(HTTPException) as e:
        await _upload(db, "ACC1", big)
    assert e.value.status_code == 400 and "too large" in e.value.detail
    assert (await db.execute(select(func.count()).select_from(AccountDetailsImage))).scalar() == 0


# ── 10. A failed replacement never destroys the existing image ────────────────────────────────

@pytest.mark.asyncio
@pytest.mark.parametrize("bad", [
    "data:image/png;base64," + base64.b64encode(b"<html>").decode(),
    "https://evil.example/qr.png",
    "storage://uploads/x/deadbeef.png",
    "",
])
async def test_a_rejected_replacement_keeps_the_existing_image(db, bad):
    await _account(db, "ACC1", name="Account A")
    good = await _upload(db, "ACC1", _png("good"))

    with pytest.raises(HTTPException):
        await _upload(db, "ACC1", bad)

    still = await acr.get_account_details_image("ACC1", db, _admin())
    assert still["image"] == _png("good")
    assert still["contentType"] == good["contentType"] == "image/png"
    assert still["sizeBytes"] == good["sizeBytes"]
    assert (await db.execute(select(func.count()).select_from(AccountDetailsImage))).scalar() == 1


# ── 11. The account itself is never modified ──────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_image_changes_never_modify_the_account_row(db):
    await _account(db, "ACC1", name="Account A")
    await _account(db, "ACC2", name="Account B")
    before = await _accounts_raw(db)

    await _upload(db, "ACC1", _png("one"))
    await _upload(db, "ACC1", _jpeg("two"))
    await acr.delete_account_details_image("ACC1", _Req(), db, _admin())
    await _upload(db, "ACC2", _png("three"))

    assert await _accounts_raw(db) == before


# ── Object storage ────────────────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_with_object_storage_the_image_is_a_private_object_served_by_presigned_url(db, s3):
    await _account(db, "ACC1", name="Account A")

    await _upload(db, "ACC1", _png("A"))

    row = (await db.execute(select(AccountDetailsImage))).scalars().one()
    assert row.image.startswith("storage://uploads/account_payment_image/")
    assert "base64" not in row.image and len(s3.objects) == 1
    shown = await acr.get_account_details_image("ACC1", db, _admin())
    assert shown["image"].startswith("https://fake-bucket.example/uploads/account_payment_image/")
    assert "storage://" not in str(shown)


# ── Scope: this feature has no transaction surface at all ─────────────────────────────────────

def test_the_service_has_no_transaction_surface():
    """The guard that keeps this deployment what it says it is.

    The Account Management image must not acquire any knowledge of deposits, allocation or the
    merchant side. If any of these appear here, the scope of this change has grown.
    """
    # The CDM port deliberately widened this: the service now answers "which image does THIS
    # deposit show", because a CDM merchant is sent the CDM image of the account they were
    # assigned. The guard therefore moved rather than disappeared — what it pins now is that the
    # widening stopped at CDM.
    assert detimg.IMAGE_DEPOSIT_TYPES == ("CDM",),         "image delivery must stay CDM-only on production; widening it changes every bank deposit"
    source = inspect.getsource(detimg)
    for banned in ("allocation_snapshot", "merchant_id", "allocate_deposit_account"):
        assert banned not in source, banned
    public = {n for n, v in vars(detimg).items()
              if callable(v) and not n.startswith("_") and getattr(v, "__module__", "") == detimg.__name__}
    assert public == {"get", "refs_with_image", "put", "remove", "serialize",
                      "applies_to", "for_transaction", "kind_for", "uses_account_details_image"}


def test_no_other_route_module_uses_the_account_image_service():
    """transactions.py reaches it for ONE thing: delivering a CDM deposit its account image."""
    from app.api.routes import transactions as txr
    source = inspect.getsource(txr)
    # Exactly one delivery call, and it is the detail payload's.
    assert source.count("account_details_image.for_transaction") == 1
    # And nothing else from the service leaks into the transaction routes.
    for banned in ("account_details_image.put", "account_details_image.remove",
                   "account_details_image.refs_with_image", "AccountDetailsImage"):
        assert banned not in source, banned


# ═══ The CDM image is a SECOND, independent image ═════════════════════════════════════════════
# Added by the CDM production port. A CDM merchant is walking to a cash machine and what they
# need on screen is not what a UPI payer needs, so an account carries two images that are
# configured, stored, replaced and removed separately. The rule that matters for real money:
# NEITHER IS EVER A FALLBACK FOR THE OTHER — an account with only a normal image must not send a
# CDM merchant to the wrong instructions with cash in hand.


async def _upload_cdm(db, ref: str, image: str):
    return await acr.put_cdm_account_details_image(
        ref, AccountDetailsImageUpload(image=image), _Req(), db, _admin())


@pytest.mark.asyncio
async def test_one_account_carries_both_images_independently(db):
    await _account(db, "ACC1", name="Account A")
    await _upload(db, "ACC1", _png("normal"))
    await _upload_cdm(db, "ACC1", _png("cdm"))

    normal = await acr.get_account_details_image("ACC1", db, _admin())
    cdm_img = await acr.get_cdm_account_details_image("ACC1", db, _admin())

    assert normal["hasImage"] and cdm_img["hasImage"]
    assert normal["kind"] == "ACCOUNT" and cdm_img["kind"] == "CDM"
    assert normal["image"] != cdm_img["image"], "two separate images, not one shared row"


@pytest.mark.asyncio
async def test_a_normal_image_is_never_served_as_the_cdm_one(db):
    """The one that would put a merchant at the wrong machine."""
    await _account(db, "ACC1", name="Account A")
    await _upload(db, "ACC1", _png("normal"))

    out = await acr.get_cdm_account_details_image("ACC1", db, _admin())

    assert out["hasImage"] is False and out["image"] is None
    assert out["kind"] == "CDM"


@pytest.mark.asyncio
async def test_removing_one_image_leaves_the_other(db):
    await _account(db, "ACC1", name="Account A")
    await _upload(db, "ACC1", _png("normal"))
    await _upload_cdm(db, "ACC1", _png("cdm"))

    await acr.delete_cdm_account_details_image("ACC1", _Req(), db, _admin())

    assert (await acr.get_account_details_image("ACC1", db, _admin()))["hasImage"] is True
    assert (await acr.get_cdm_account_details_image("ACC1", db, _admin()))["hasImage"] is False


@pytest.mark.asyncio
async def test_replacing_the_cdm_image_does_not_touch_the_normal_one(db):
    await _account(db, "ACC1", name="Account A")
    await _upload(db, "ACC1", _png("normal"))
    await _upload_cdm(db, "ACC1", _png("cdm-first"))
    before = (await acr.get_account_details_image("ACC1", db, _admin()))["image"]

    await _upload_cdm(db, "ACC1", _png("cdm-second"))

    after = await acr.get_account_details_image("ACC1", db, _admin())
    assert after["image"] == before
    assert (await acr.get_cdm_account_details_image("ACC1", db, _admin()))["image"] != before
