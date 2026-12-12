"""Secure Payment Link workflow remediation: method-specific details, proof submission, approval.

Reuses the harness of ``test_secure_payments`` (real FastAPI app over ASGI, per-request session with
commit/rollback, throwaway SQLite — or PostgreSQL when SECURE_PG_DSN is set). No production
reference ids are consumed and no real financial record is touched: every balance below is in the
test's own scratch database.

Phase 1 — a player is shown ONLY the fields of the deposit's own payment method.
Phase 2 — the player's UTR + screenshot reach the Admin (the exact payload the page sends).
Phase 3 — the Admin's approval credits the merchant once; a rejection and a player submission never do.
"""
from __future__ import annotations

import asyncio
import base64
import io
import os
from datetime import date

import pytest
from sqlalchemy import func, select, update

from app.models.models import AccountMaster, AccountType, AdminUpi, AuditLog, SecurePaymentSession, Transaction, TxStatus, User
from test_secure_payments import (  # noqa: F401 — `env` is a fixture
    ACCOUNTS, JPEG, PNG, WEBP, UPI_ID, data_url, real_image, UTR, _assign, _create, _events, _linked, _merchant_row, _notes, _open, _paid,
    _pay, _sessions, _tx, _with_link, env,
)

BANK_ONLY = {"bankName", "accountNumber", "ifsc", "branch"}
# Never in any player response, whatever the method.
INTERNAL = {"accountRef", "accountType", "adminRef", "highestCredit", "merchantName", "merchantId"}


async def _upi(env, account="ACC1"):
    """The shared fixture already gives ACC1/ACC2 an active UPI ID; kept so each test states intent."""
    return None


async def _details(req, **extra):
    r = await req.player.post("/api/secure-payments/details", json={"token": req.token, **extra})
    assert r.status_code == 200, r.text
    return r.json()


async def _summary(env, client=None):
    r = await (client or env.merchant).get("/api/transactions/summary")
    assert r.status_code == 200, r.text
    return r.json()


async def _set_fee(env, pct=2.0):
    async with env.Session() as db:
        await db.execute(update(User).where(User.name == "BELLAGIO").values(pay_in_fee=pct))
        await db.commit()


# ═══ PHASE 1 — payment-method-specific details ═══════════════════════════════════════════════════
@pytest.mark.asyncio
async def test_p1_upi_player_gets_upi_and_no_bank_fields(env):
    await _upi(env)
    req = await _open(env, await _linked(env, "UPI", adminUpiId=UPI_ID))
    d = await _details(req)
    assert d["upiId"] == UPI_ID and d["paymentMethod"] == "UPI"
    assert d["amount"] == 5000.0 and d["ref"] and d["accountName"] == ACCOUNTS["ACC1"]["account_name"]
    assert not (BANK_ONLY & set(d)), d                      # absent, not merely null
    assert not (INTERNAL & set(d)), d
    blob = str(d)
    for secret in (ACCOUNTS["ACC1"]["account_number"], ACCOUNTS["ACC1"]["ifsc_code"],
                   ACCOUNTS["ACC1"]["bank_name"], "ACC1"):
        assert secret not in blob


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["NEFT", "RTGS", "IMPS"])
async def test_p1_bank_transfer_player_gets_bank_and_no_upi(env, method):
    await _upi(env)                              # the account HAS a UPI ID — it must still not leak
    req = await _open(env, await _linked(env, method))
    d = await _details(req)
    a = ACCOUNTS["ACC1"]
    assert (d["accountName"], d["bankName"], d["accountNumber"], d["ifsc"], d["branch"]) == (
        a["account_name"], a["bank_name"], a["account_number"], a["ifsc_code"], "Mumbai")
    assert d["paymentMethod"] == method and d["amount"] == 5000.0 and d["ref"]
    assert "upiId" not in d and UPI_ID not in str(d), d
    assert not (INTERNAL & set(d)), d


@pytest.mark.asyncio
@pytest.mark.parametrize("method,forbidden", [("NEFT", "upiId"), ("UPI", "accountNumber")])
async def test_p1_player_cannot_steer_the_method(env, method, forbidden):
    """The method is read from the original deposit. Anything the browser sends — body fields, query
    string, headers — is ignored, so tampering cannot reveal the other method's fields."""
    await _upi(env)
    req = await _open(env, await _linked(env, method, **({"adminUpiId": UPI_ID} if method == "UPI" else {})))
    other = "UPI" if method != "UPI" else "NEFT"
    r = await req.player.post(
        f"/api/secure-payments/details?paymentMethod={other}&depositType={other}",
        json={"token": req.token, "paymentMethod": other, "depositType": other, "method": other,
              "includeBank": True, "includeUpi": True},
        headers={"X-Payment-Method": other})
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["paymentMethod"] == method and forbidden not in d, d


async def _bare_account(env, ref="NOUPI", **fields):
    async with env.Session() as db:
        db.add(AccountMaster(
            reference_number=ref, branch="Mumbai", account_type=AccountType.CURRENT, status="ACTIVE",
            created_date=date.today(), created_time="10:00:00", highest_credit=500000.0,
            highest_debit=50000.0, bank_daily_credit_limit=500000.0, bank_daily_debit_limit=50000.0,
            cdm_daily_limit=500000.0, **{**dict(account_number="770011223344", ifsc_code="SBIN0001234",
            bank_name="SBI", account_name="Bare Co"), **fields}))
        await db.commit()


@pytest.mark.asyncio
async def test_p1_upi_deposit_on_an_account_without_a_upi_id_gets_no_link(env):
    await _bare_account(env)
    req = await _create(env, "UPI")
    r = await _assign(env, req, "NOUPI")
    assert r.status_code == 409 and "UPI ID" in r.json()["detail"], r.text
    tx = await _tx(env, req)
    assert tx.status != TxStatus.ACCOUNT_SUBMITTED and not await _sessions(env, req)
    assert (await _merchant_row(env, req)).get("secureLink") is None


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", ["not a upi", "nohandle", "@bank", "a b@bank"])
async def test_p1_a_malformed_upi_id_is_not_usable(env, bad):
    await _bare_account(env, "BADUPI")
    req = await _create(env, "UPI")
    r = await _assign(env, req, "BADUPI", adminUpiId=bad)
    assert r.status_code == 409, r.text
    assert not await _sessions(env, req)


@pytest.mark.asyncio
async def test_p1_upi_deposit_with_an_active_upi_id_still_gets_a_link(env):
    req = await _create(env, "UPI")
    assert (await _assign(env, req, "ACC1")).status_code == 200
    assert [s.status for s in await _sessions(env, req)] == ["ACTIVE"]


@pytest.mark.asyncio
async def test_p1_bank_deposit_needs_account_number_and_ifsc(env):
    await _bare_account(env, "NOBANK", account_number="", ifsc_code="")
    req = await _create(env, "NEFT")
    r = await _assign(env, req, "NOBANK")
    assert r.status_code == 409, r.text
    assert not await _sessions(env, req)


@pytest.mark.asyncio
async def test_p1_automatic_allocation_to_a_upi_less_account_issues_no_link(env):
    """Automatic allocation that lands on an account with no UPI ID must fail closed: the deposit is
    marked secure with NO link, and nothing about any account reaches the merchant."""
    await _bare_account(env, "AUTO")
    async with env.Session() as db:      # only the UPI-less account stays eligible
        for ref in ("ACC1", "ACC2"):
            (await db.execute(select(AccountMaster).where(AccountMaster.reference_number == ref))).scalar_one().status = "INACTIVE"
        await db.commit()
    env.automation["on"] = True
    req = await _create(env, "UPI")
    tx = await _tx(env, req)
    assert tx.status != TxStatus.ACCOUNT_SUBMITTED and not await _sessions(env, req)
    row = await _merchant_row(env, req)
    assert row.get("secureLink") is None and "AUTO" not in str(row) and "770011223344" not in str(row)


@pytest.mark.asyncio
async def test_p1_admin_keeps_the_full_account_selection(env):
    """The Admin still sees what they assigned — only the PLAYER's view is method-filtered."""
    await _upi(env)
    req = await _paid(env, method="UPI", adminUpiId=UPI_ID)
    rec = (await env.admin.get(f"/api/transactions/{req.txn}/secure-link")).json()
    bank = rec["session"]["bankDetails"]
    assert bank["accountNumber"] == ACCOUNTS["ACC1"]["account_number"] and bank["upiId"] == UPI_ID
    assert rec["session"]["paymentMethod"] == "UPI" and (await _tx(env, req)).deposit_type == "UPI"


# ═══ PHASE 2 — proof submission ═════════════════════════════════════════════════════════════════
async def _page_submit(req, utr=UTR, proofs=None, csrf=None):
    """Exactly what PlayerPaymentPage sends: {token, utr, proofs:[dataUrl]} + the CSRF header."""
    return await req.player.post(
        "/api/secure-payments/submit-proof",
        json={"token": req.token, "utr": utr, "proofs": [PNG] if proofs is None else proofs},
        headers={"X-CSRF-Token": req.csrf if csrf is None else csrf})


@pytest.mark.asyncio
async def test_p2_the_pages_own_payload_is_accepted_and_reaches_admin(env):
    req = await _open(env, await _linked(env))
    r = await _page_submit(req)
    assert r.status_code == 200 and r.json() == {"ok": True, "status": "PROOF_SUBMITTED"}, r.text
    tx, s = await _tx(env, req), (await _sessions(env, req))[0]
    assert tx.status == TxStatus.SLIP_SUBMITTED and tx.status != TxStatus.DEPOSITED
    assert s.submitted_utr == UTR and s.proof_submitted_at is not None
    rec = (await env.admin.get(f"/api/transactions/{req.txn}/secure-link")).json()
    assert rec["status"] == "PROOF_SUBMITTED" and rec["canApprove"]
    assert rec["session"]["utr"] == UTR and rec["session"]["proofs"] and rec["session"]["proofSubmittedAt"]
    assert rec["session"]["amount"] == 5000.0 and rec["session"]["merchantName"] == "BELLAGIO"
    # Admin transaction list carries the submitted deposit as awaiting Mark Deposited.
    row = (await env.admin.get(f"/api/transactions/{req.txn}/detail")).json()
    assert row["status"] == "SLIP_SUBMITTED" and row["secureStatus"] == "PROOF_SUBMITTED"


@pytest.mark.asyncio
@pytest.mark.parametrize("utr", ["", "   ", "12345", "has space 123456", "bad*chars"])
async def test_p2_missing_or_bad_utr_is_a_plain_message(env, utr):
    req = await _open(env, await _linked(env))
    r = await _page_submit(req, utr=utr)
    assert r.status_code == 400 and isinstance(r.json()["detail"], str), r.text
    assert (await _tx(env, req)).status == TxStatus.ACCOUNT_SUBMITTED


@pytest.mark.asyncio
@pytest.mark.parametrize("proofs", [[], [""], None])
async def test_p2_missing_screenshot_is_refused(env, proofs):
    req = await _open(env, await _linked(env))
    r = await req.player.post("/api/secure-payments/submit-proof",
                              json={"token": req.token, "utr": UTR, **({"proofs": proofs} if proofs is not None else {})},
                              headers={"X-CSRF-Token": req.csrf})
    assert r.status_code == 400 and isinstance(r.json()["detail"], str), r.text


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", [
    "data:text/plain;base64," + base64.b64encode(b"hello").decode(),
    "data:image/gif;base64," + base64.b64encode(b"GIF89a").decode(),
    "data:application/octet-stream;base64," + base64.b64encode(b"x").decode(),
])
async def test_p2_invalid_format_is_refused(env, bad):
    req = await _open(env, await _linked(env))
    r = await _page_submit(req, proofs=[bad])
    assert r.status_code == 400 and isinstance(r.json()["detail"], str), r.text


@pytest.mark.asyncio
async def test_p2_oversized_screenshot_is_refused(env):
    req = await _open(env, await _linked(env))
    big = "data:image/png;base64," + base64.b64encode(b"\x89PNG" + b"0" * (6 * 1024 * 1024)).decode()
    r = await _page_submit(req, proofs=[big])
    assert r.status_code == 400 and isinstance(r.json()["detail"], str), r.text
    assert (await _tx(env, req)).status == TxStatus.ACCOUNT_SUBMITTED


@pytest.mark.asyncio
@pytest.mark.parametrize("payload", [{"token": "x"}, {"utr": UTR}, {"token": 5, "utr": UTR}, {"token": "x", "utr": UTR, "proofs": "not-a-list"}])
async def test_p2_a_malformed_body_never_returns_a_structured_error_or_echoes_input(env, payload):
    """FastAPI's default 422 is a LIST of objects that echoes the input; rendering it crashed the
    page (blank screen). It is now one safe sentence."""
    r = await env.client().post("/api/secure-payments/submit-proof", json=payload)
    assert r.status_code == 422 and isinstance(r.json()["detail"], str), r.text
    assert r.headers["cache-control"] == "no-store"
    assert UTR not in r.text


@pytest.mark.asyncio
async def test_p2_other_routes_keep_the_standard_validation_error(env):
    r = await env.merchant.post("/api/transactions/deposit", json={})
    assert r.status_code == 422 and isinstance(r.json()["detail"], list)


@pytest.mark.asyncio
async def test_p2_duplicate_submission_is_taken_once(env):
    req = await _open(env, await _linked(env))
    first = await _page_submit(req)
    second = await _page_submit(req, utr="UTR000000000999")
    assert first.status_code == 200 and second.status_code == 409
    assert isinstance(second.json()["detail"], str)
    s = (await _sessions(env, req))[0]
    assert s.submitted_utr == UTR                                   # the first one stands
    assert len(await _events(env, "PROOF_SUBMITTED")) == 1


@pytest.mark.asyncio
async def test_p2_wrong_csrf_and_no_device_cookie_store_nothing(env):
    req = await _open(env, await _linked(env))
    assert (await _page_submit(req, csrf="wrong")).status_code == 403
    stranger = env.client()
    r = await stranger.post("/api/secure-payments/submit-proof", json={"token": req.token, "utr": UTR, "proofs": [PNG]},
                            headers={"X-CSRF-Token": req.csrf})
    assert r.status_code == 403
    assert (await _tx(env, req)).status == TxStatus.ACCOUNT_SUBMITTED
    assert (await _sessions(env, req))[0].submitted_utr is None


@pytest.mark.asyncio
async def test_p2_a_merchant_device_is_still_blocked_from_submitting(env):
    req = await _open(env, await _linked(env))
    r = await req.player.post(
        "/api/secure-payments/submit-proof", json={"token": req.token, "utr": UTR, "proofs": [PNG]},
        headers={"X-CSRF-Token": req.csrf, "Authorization": env.merchant.headers["Authorization"]})
    assert r.status_code in (403, 404), r.text
    assert (await _tx(env, req)).status == TxStatus.ACCOUNT_SUBMITTED


@pytest.mark.asyncio
async def test_p2_submission_does_not_credit_the_merchant(env):
    await _set_fee(env)
    before = await _summary(env)
    req = await _paid(env)
    after = await _summary(env)
    assert after["totalDeposit"] == before["totalDeposit"] == 0
    assert after["availableBalance"] == before["availableBalance"]
    assert (await _tx(env, req)).status == TxStatus.SLIP_SUBMITTED


# ═══ PHASE 2b — proof CONTENT is validated by a real decoder ═════════════════════════════════════
PDF_OK = data_url(b"%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF\n", "application/pdf")
_PNG_BYTES = real_image("PNG", (64, 64))
_JPG_BYTES = real_image("JPEG", (64, 64))


def _big_flat_png(w=7000, h=7000) -> bytes:
    import io
    from PIL import Image
    buf = io.BytesIO()
    Image.new("1", (w, h), 1).save(buf, format="PNG", optimize=False)
    return buf.getvalue()


def _mpo_bytes() -> bytes:
    from PIL import Image
    base = Image.effect_noise((96, 72), 60).convert("RGB")
    buf = io.BytesIO()
    base.save(buf, format="MPO", save_all=True, append_images=[base.resize((96, 72))])
    return buf.getvalue()


_MPO_BYTES = _mpo_bytes()

_BAD_PROOFS = {
    "truncated_mpo": data_url(_MPO_BYTES[: int(len(_MPO_BYTES) * 0.6)], "image/jpeg"),
    "mpo_labelled_png": data_url(_MPO_BYTES, "image/png"),
    "png_magic_then_junk": data_url(b"\x89PNG\r\n\x1a\n" + b"this is not image data" * 20, "image/png"),
    "jpeg_magic_then_junk": data_url(b"\xff\xd8\xff\xe0" + b"junk" * 50, "image/jpeg"),
    "text_as_png": data_url(b"just some text, not a picture", "image/png"),
    "html_as_jpeg": data_url(b"<html><script>alert(1)</script></html>", "image/jpeg"),
    "zip_as_png": data_url(b"PK\x03\x04" + b"\x00" * 64, "image/png"),
    "empty_png": "data:image/png;base64,",
    "truncated_png": data_url(_PNG_BYTES[: len(_PNG_BYTES) // 2], "image/png"),
    "truncated_jpeg": data_url(_JPG_BYTES[: len(_JPG_BYTES) // 2], "image/jpeg"),
    "header_only_png": data_url(_PNG_BYTES[:33], "image/png"),
    "corrupted_png_body": data_url(_PNG_BYTES[:40] + b"\x00" * (len(_PNG_BYTES) - 40), "image/png"),
    "jpeg_labelled_png": data_url(_JPG_BYTES, "image/png"),
    "png_labelled_jpeg": data_url(_PNG_BYTES, "image/jpeg"),
    "png_labelled_webp": data_url(_PNG_BYTES, "image/webp"),
    "real_gif_declared_png": data_url(real_image("GIF"), "image/png"),
    "real_bmp_declared_jpeg": data_url(real_image("BMP"), "image/jpeg"),
    "real_tiff_declared_png": data_url(real_image("TIFF"), "image/png"),
    "real_gif_own_type": data_url(real_image("GIF"), "image/gif"),
    "real_bmp_own_type": data_url(real_image("BMP"), "image/bmp"),
    "svg_with_script": data_url(b"<svg xmlns='http://www.w3.org/2000/svg'><script>1</script></svg>", "image/svg+xml"),
    "fake_pdf": data_url(b"hello, I am not a pdf", "application/pdf"),
    "pdf_without_eof": data_url(b"%PDF-1.4\n1 0 obj<<>>endobj\n", "application/pdf"),
    "not_base64": "data:image/png;base64,@@@@not base64@@@@",
    "no_base64_marker": "data:image/png," + base64.b64encode(_PNG_BYTES).decode(),
    "storage_reference": "storage://secure_proofs/someone-elses-object.png",
    "http_url": "https://evil.example/receipt.png",
    "raw_base64_no_header": base64.b64encode(_PNG_BYTES).decode(),
    "pixel_bomb": data_url(_big_flat_png(), "image/png"),
}


async def _assert_nothing_happened(env, req):
    tx, s = await _tx(env, req), (await _sessions(env, req))[0]
    assert tx.status == TxStatus.ACCOUNT_SUBMITTED, tx.status           # never SLIP_SUBMITTED
    assert s.status == "ACTIVE" and s.submitted_utr is None
    assert s.submitted_proofs is None and s.proof_submitted_at is None  # nothing stored
    assert not await _events(env, "PROOF_SUBMITTED")
    assert "proof submitted" not in await _notes(env, 1)                # Admin was not alerted


@pytest.mark.asyncio
@pytest.mark.parametrize("name", sorted(_BAD_PROOFS))
async def test_p2b_fake_corrupt_or_unsupported_proof_is_refused_and_stores_nothing(env, name):
    req = await _open(env, await _linked(env))
    r = await _page_submit(req, proofs=[_BAD_PROOFS[name]])
    assert r.status_code == 400 and isinstance(r.json()["detail"], str), (name, r.status_code, r.text[:200])
    await _assert_nothing_happened(env, req)
    # the player can simply retry with a genuine image
    ok = await _page_submit(req, proofs=[PNG])
    assert ok.status_code == 200, ok.text
    assert (await _tx(env, req)).status == TxStatus.SLIP_SUBMITTED


@pytest.mark.asyncio
@pytest.mark.parametrize("name,proof", [("png", PNG), ("jpeg", JPEG), ("webp", WEBP), ("pdf", PDF_OK),
                                        ("mpo", data_url(_MPO_BYTES, "image/jpeg"))])
async def test_p2b_genuine_files_still_work(env, name, proof):
    req = await _open(env, await _linked(env))
    r = await _page_submit(req, proofs=[proof])
    assert r.status_code == 200 and r.json()["status"] == "PROOF_SUBMITTED", (name, r.text)
    tx, s = await _tx(env, req), (await _sessions(env, req))[0]
    assert tx.status == TxStatus.SLIP_SUBMITTED and s.proof_submitted_at is not None
    rec = (await env.admin.get(f"/api/transactions/{req.txn}/secure-link")).json()
    assert rec["session"]["proofs"] and rec["canApprove"]


@pytest.mark.asyncio
async def test_p2b_one_bad_file_in_a_batch_stores_none_of_them(env):
    req = await _open(env, await _linked(env))
    r = await _page_submit(req, proofs=[PNG, _BAD_PROOFS["truncated_png"]])
    assert r.status_code == 400, r.text
    await _assert_nothing_happened(env, req)


@pytest.mark.asyncio
async def test_p2b_a_phone_sized_jpeg_is_accepted(env):
    import io
    from PIL import Image
    buf = io.BytesIO()
    Image.effect_noise((1600, 1200), 80).convert("RGB").save(buf, format="JPEG", quality=90)
    assert 100_000 < len(buf.getvalue()) < 5 * 1024 * 1024
    req = await _open(env, await _linked(env))
    assert (await _page_submit(req, proofs=[data_url(buf.getvalue(), "image/jpeg")])).status_code == 200


@pytest.mark.asyncio
async def test_p2b_the_legacy_single_proof_field_is_validated_too(env):
    req = await _open(env, await _linked(env))
    r = await req.player.post("/api/secure-payments/submit-proof",
                              json={"token": req.token, "utr": UTR, "proof": _BAD_PROOFS["png_magic_then_junk"]},
                              headers={"X-CSRF-Token": req.csrf})
    assert r.status_code == 400
    await _assert_nothing_happened(env, req)


@pytest.mark.asyncio
async def test_p2b_a_rejected_image_does_not_consume_the_link_or_alert_anyone(env):
    req = await _open(env, await _linked(env))
    for _ in range(3):
        assert (await _page_submit(req, proofs=[_BAD_PROOFS["text_as_png"]])).status_code == 400
    s = (await _sessions(env, req))[0]
    assert s.status == "ACTIVE" and s.opening_count == 1
    assert "Suspicious" not in await _notes(env, 1)


# ═══ PHASE 3 — Admin verification and the merchant's credit ═════════════════════════════════════
async def _audit_count(env, action, ref):
    async with env.Session() as db:
        return (await db.execute(select(func.count()).select_from(AuditLog).where(
            AuditLog.action_type == action, AuditLog.entity_id == ref))).scalar_one()


@pytest.mark.asyncio
async def test_p3_approval_credits_the_wallet_exactly_once(env):
    await _set_fee(env, 2.0)
    before = await _summary(env)
    req = await _paid(env)
    mid = await _summary(env)
    assert mid["availableBalance"] == before["availableBalance"]          # proof alone credits nothing
    codes = []
    for _ in range(3):                                                    # repeated clicks / retries
        r = await env.admin.post(f"/api/transactions/{req.txn}/done")
        codes.append(r.status_code)
        assert r.json()["status"] == "DEPOSITED"
    assert codes == [200, 200, 200]
    after = await _summary(env)
    assert after["totalDeposit"] == before["totalDeposit"] + 5000.0
    assert after["depositCommission"] == pytest.approx(100.0)             # 2% — the existing rule
    assert after["availableBalance"] == pytest.approx(before["availableBalance"] + 4900.0)
    assert after["depositCount"] == before["depositCount"] + 1
    # one transaction, one approval record, one audit event
    async with env.Session() as db:
        n = (await db.execute(select(func.count()).select_from(Transaction))).scalar_one()
    assert n == 1
    assert len(await _events(env, "PROOF_APPROVED")) == 1
    assert await _audit_count(env, "ADMIN_APPROVED", req.ref) == 1
    tx = await _tx(env, req)
    assert tx.approved_by == "Priya Nair" and tx.admin_action_at is not None
    assert (await _merchant_row(env, req))["status"] == "DEPOSITED"


@pytest.mark.asyncio
async def test_p3_rejection_requires_a_reason_and_never_credits(env):
    await _set_fee(env, 2.0)
    before = await _summary(env)
    req = await _paid(env)
    assert (await env.admin.post(f"/api/transactions/{req.txn}/reject", json={"reason": " "})).status_code == 400
    r = await env.admin.post(f"/api/transactions/{req.txn}/reject", json={"reason": "UTR not found in statement"})
    assert r.status_code == 200 and r.json()["status"] == "REJECTED"
    now = await _summary(env)
    for k in ("totalDeposit", "availableBalance", "totalAvailableBalance", "depositCommission"):
        assert now[k] == before[k], k
    tx = await _tx(env, req)
    assert tx.reject_reason == "UTR not found in statement" and tx.admin_action_at is not None
    s = (await _sessions(env, req))[0]
    assert s.status == "REJECTED" and s.verified_by == "Priya Nair"
    assert (await env.admin.post(f"/api/transactions/{req.txn}/done")).status_code == 409   # final


@pytest.mark.asyncio
async def test_p3_only_the_admin_can_decide(env):
    req = await _paid(env)
    for who in (env.merchant, env.supervisor, env.manager, env.stranger):
        assert (await who.post(f"/api/transactions/{req.txn}/done")).status_code in (403, 409)
        assert (await who.post(f"/api/transactions/{req.txn}/reject", json={"reason": "x"})).status_code in (403, 409)
    assert (await _tx(env, req)).status == TxStatus.SLIP_SUBMITTED


@pytest.mark.asyncio
async def test_p3_merchant_sees_status_only_before_and_after_approval(env):
    req = await _paid(env)
    row = await _merchant_row(env, req)
    assert row["status"] == "SLIP_SUBMITTED" and row["secureStatus"] == "PROOF_SUBMITTED"
    blob = str(row)
    for secret in (UTR, "ACC1", ACCOUNTS["ACC1"]["account_number"], ACCOUNTS["ACC1"]["ifsc_code"]):
        assert secret not in blob
    await env.admin.post(f"/api/transactions/{req.txn}/done")
    row = await _merchant_row(env, req)
    assert row["status"] == "DEPOSITED"
    for secret in (UTR, ACCOUNTS["ACC1"]["account_number"]):
        assert secret not in str(row)


@pytest.mark.asyncio
async def test_p3_ordinary_deposit_approval_is_unchanged(env):
    """A deposit with no secure link still goes through the very same /done and credits once."""
    from app.core.config import settings
    settings.SECURE_LINKS_ENABLED = False
    try:
        await _set_fee(env, 0.0)
        req = await _create(env, "IMPS")
        assert (await _assign(env, req, "ACC1")).status_code == 200
        async with env.Session() as db:
            tx = await db.get(Transaction, req.tx_id)
            tx.status = TxStatus.SLIP_SUBMITTED
            await db.commit()
        r = await env.admin.post(f"/api/transactions/{req.txn}/done")
        assert r.status_code == 200 and r.json()["status"] == "DEPOSITED"
        assert (await env.admin.post(f"/api/transactions/{req.txn}/done")).status_code == 200
        assert (await _summary(env))["totalDeposit"] == 5000.0
    finally:
        settings.SECURE_LINKS_ENABLED = True


# ═══ PostgreSQL only: real row locks (SQLite ignores FOR UPDATE) ═════════════════════════════════
_pg = pytest.mark.skipif(not os.environ.get("SECURE_PG_DSN"),
                         reason="SECURE_PG_DSN not set (PostgreSQL required)")


@_pg
@pytest.mark.asyncio
@pytest.mark.parametrize("attempt", range(3))
async def test_pg_concurrent_approval_credits_once(env, attempt):
    await _set_fee(env, 2.0)
    req = await _paid(env)
    before = await _summary(env)
    res = await asyncio.gather(*[env.admin.post(f"/api/transactions/{req.txn}/done") for _ in range(6)])
    assert all(r.status_code == 200 and r.json()["status"] == "DEPOSITED" for r in res), [r.text for r in res]
    after = await _summary(env)
    assert after["totalDeposit"] == before["totalDeposit"] + 5000.0
    assert after["availableBalance"] == pytest.approx(before["availableBalance"] + 4900.0)
    assert len(await _events(env, "PROOF_APPROVED")) == 1
    assert await _audit_count(env, "ADMIN_APPROVED", req.ref) == 1
    async with env.Session() as db:
        assert (await db.execute(select(func.count()).select_from(Transaction))).scalar_one() == 1


@_pg
@pytest.mark.asyncio
@pytest.mark.parametrize("attempt", range(3))
async def test_pg_concurrent_approve_and_reject_never_both_apply(env, attempt):
    await _set_fee(env, 0.0)
    req = await _paid(env)
    calls = [env.admin.post(f"/api/transactions/{req.txn}/done"),
             env.admin.post(f"/api/transactions/{req.txn}/reject", json={"reason": "no"})]
    res = await asyncio.gather(*(calls if attempt % 2 == 0 else calls[::-1]))
    assert sorted(r.status_code for r in res) == [200, 409]
    deposited = (await _summary(env))["totalDeposit"]
    assert deposited == (5000.0 if (await _tx(env, req)).status == TxStatus.DEPOSITED else 0.0)


@_pg
@pytest.mark.asyncio
async def test_pg_concurrent_proof_submissions_store_one(env):
    req = await _open(env, await _linked(env))
    res = await asyncio.gather(*[_page_submit(req, utr=f"UTR00000000{n:04d}") for n in range(4)])
    assert sorted(r.status_code for r in res) == [200, 409, 409, 409]
    assert len(await _events(env, "PROOF_SUBMITTED")) == 1
