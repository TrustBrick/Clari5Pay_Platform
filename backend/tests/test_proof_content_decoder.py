"""Unit tests for ``app.core.uploads.validate_proof_content`` (the player-proof decoder check).

Pure functions, no database. Covers: no process-wide warning-filter changes under concurrency,
MPO (multi-picture JPEG) handling, and that the existing protections are preserved.
"""
import base64
import inspect
import io
import os
import threading
import warnings

import pytest
from fastapi import HTTPException
from PIL import Image

from app.core import uploads
from app.core.uploads import validate_proof_content


def _du(raw: bytes, mime: str) -> str:
    return f"data:{mime};base64," + base64.b64encode(raw).decode()


def _img(fmt: str, size=(160, 120), **kw) -> bytes:
    buf = io.BytesIO()
    Image.effect_noise(size, 60).convert("RGB").save(buf, format=fmt, **kw)
    return buf.getvalue()


def _mpo(frames=2) -> bytes:
    base = Image.effect_noise((160, 120), 60).convert("RGB")
    buf = io.BytesIO()
    base.save(buf, format="MPO", save_all=True,
              append_images=[base.resize((160, 120)) for _ in range(frames - 1)])
    return buf.getvalue()


JPG, PNG_B, MPO = _img("JPEG"), _img("PNG"), _mpo()


def _ok(value):
    assert validate_proof_content(value) == value


def _refused(value, status=400):
    with pytest.raises(HTTPException) as e:
        validate_proof_content(value)
    assert e.value.status_code == status and isinstance(e.value.detail, str)
    return e.value.detail


# ── 1. process-wide warning filters ───────────────────────────────────────────────────────────
def test_decoder_source_never_touches_warning_filters():
    src = inspect.getsource(uploads._decode_image_bytes)
    assert "catch_warnings" not in src and "simplefilter" not in src and "filterwarnings" not in src


def test_concurrent_decoding_does_not_change_or_leak_warning_filters():
    sources = [_du(PNG_B, "image/png"), _du(JPG, "image/jpeg"), _du(MPO, "image/jpeg"),
               _du(_img("WEBP"), "image/webp"), _du(JPG[: len(JPG) // 2], "image/jpeg"),
               _du(b"not an image", "image/png")]
    before = list(warnings.filters)
    errors = []

    def work():
        for i in range(120):
            try:
                validate_proof_content(sources[i % len(sources)])
            except HTTPException:
                pass                               # expected for the invalid ones
            except Exception as exc:               # noqa: BLE001 — anything else is a bug
                errors.append(repr(exc))

    threads = [threading.Thread(target=work) for _ in range(8)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert not errors, errors[:3]
    assert warnings.filters == before, "decoding changed the process-wide warning filters"


# ── 2. MPO ────────────────────────────────────────────────────────────────────────────────────
def test_valid_mpo_is_accepted_when_declared_jpeg():
    assert Image.open(io.BytesIO(MPO)).format == "MPO"        # guards the premise of this test
    _ok(_du(MPO, "image/jpeg"))
    _ok(_du(MPO, "image/jpg"))
    _ok(_du(_mpo(frames=3), "image/jpeg"))


def test_plain_jpeg_png_webp_still_accepted():
    _ok(_du(JPG, "image/jpeg"))
    _ok(_du(PNG_B, "image/png"))
    _ok(_du(_img("WEBP"), "image/webp"))


@pytest.mark.parametrize("fraction", [0.3, 0.5, 0.6, 0.8, 0.95])
def test_truncated_mpo_is_rejected(fraction):
    _refused(_du(MPO[: int(len(MPO) * fraction)], "image/jpeg"))


def test_mpo_with_corrupt_picture_index_is_rejected():
    i = MPO.find(b"MPF\x00")
    assert i > 0
    bad = bytearray(MPO)
    bad[i + 4: i + 24] = os.urandom(20)
    with warnings.catch_warnings():                           # Pillow warns about the fallback
        warnings.simplefilter("ignore")
        _refused(_du(bytes(bad), "image/jpeg"))


def test_mpo_header_only_or_junk_is_rejected():
    _refused(_du(MPO[:40], "image/jpeg"))
    _refused(_du(b"\xff\xd8\xff\xe0" + os.urandom(300), "image/jpeg"))
    _refused(_du(MPO[:60] + b"\x00" * (len(MPO) - 60), "image/jpeg"))


def test_mpo_is_not_accepted_under_any_other_declared_type():
    for mime in ("image/png", "image/webp"):
        _refused(_du(MPO, mime))


def test_mpo_with_too_many_pictures_is_rejected():
    _refused(_du(_mpo(frames=uploads._MAX_MPO_FRAMES + 1), "image/jpeg"))


# ── 3. unrelated mislabelling stays rejected ─────────────────────────────────────────────────
_MISLABELLED = {
    "png_as_jpeg": (PNG_B, "image/jpeg"), "jpeg_as_png": (JPG, "image/png"),
    "png_as_webp": (PNG_B, "image/webp"), "jpeg_as_webp": (JPG, "image/webp"),
    "webp_as_png": (_img("WEBP"), "image/png"), "webp_as_jpeg": (_img("WEBP"), "image/jpeg"),
    "gif_as_png": (_img("GIF"), "image/png"), "gif_as_jpeg": (_img("GIF"), "image/jpeg"),
    "bmp_as_jpeg": (_img("BMP"), "image/jpeg"), "tiff_as_png": (_img("TIFF"), "image/png"),
    "html_as_jpeg": (b"<html></html>", "image/jpeg"), "text_as_png": (b"plain text", "image/png"),
}


@pytest.mark.parametrize("name", sorted(_MISLABELLED))
def test_mislabelled_or_unrelated_formats_stay_rejected(name):
    raw, mime = _MISLABELLED[name]
    _refused(_du(raw, mime))


# ── 4. existing protections preserved ────────────────────────────────────────────────────────
def test_pixel_cap_still_enforced(monkeypatch):
    monkeypatch.setattr(uploads, "MAX_PROOF_PIXELS", 100 * 100)
    _refused(_du(PNG_B, "image/png"))                          # 160x120 > 100x100
    _refused(_du(MPO, "image/jpeg"))
    monkeypatch.setattr(uploads, "MAX_PROOF_PIXELS", 160 * 120)
    _ok(_du(PNG_B, "image/png"))


def test_second_mpo_picture_over_pixel_cap_is_rejected(monkeypatch):
    base = Image.effect_noise((100, 100), 60).convert("RGB")
    buf = io.BytesIO()
    base.save(buf, format="MPO", save_all=True, append_images=[base.resize((300, 300))])
    monkeypatch.setattr(uploads, "MAX_PROOF_PIXELS", 150 * 150)
    _refused(_du(buf.getvalue(), "image/jpeg"))


def test_size_cap_still_enforced():
    big = _du(PNG_B + b"\x00" * 2048, "image/png")
    assert "too large" in _refused_with(big, max_bytes=1024)


def _refused_with(value, **kw):
    with pytest.raises(HTTPException) as e:
        validate_proof_content(value, **kw)
    return e.value.detail


_NON_DATA = {
    "bad_base64": "data:image/png;base64,@@@not base64@@@", "empty_payload": "data:image/png;base64,",
    "no_base64_marker": "data:image/png,AAAA", "storage_ref": "storage://secure_proofs/x.png",
    "http_url": "https://evil.example/x.png", "raw_base64": base64.b64encode(PNG_B).decode(),
    "empty": "", "none": None, "number": 12345,
}


@pytest.mark.parametrize("name", sorted(_NON_DATA))
def test_base64_and_non_data_url_protections_preserved(name):
    value = _NON_DATA[name]
    with pytest.raises(HTTPException) as e:
        validate_proof_content(value)
    assert e.value.status_code == 400


@pytest.mark.parametrize("mime", ["image/gif", "image/bmp", "image/svg+xml", "text/html", "application/zip"])
def test_unsupported_types_stay_rejected(mime):
    assert "Unsupported" in _refused(_du(b"x" * 64, mime))


def test_pdf_checks_unchanged():
    _ok(_du(b"%PDF-1.4\n1 0 obj<<>>endobj\n%%EOF\n", "application/pdf"))
    _refused(_du(b"not a pdf", "application/pdf"))
    _refused(_du(b"%PDF-1.4\nno end marker", "application/pdf"))
