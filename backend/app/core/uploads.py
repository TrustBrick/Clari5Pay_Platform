"""Centralised validation for base64 data-URL uploads (images / PDFs).

Every upload in the platform is a data URL embedded in a JSON body. This enforces a per-file
size limit and an allowed MIME-type whitelist, with clear error messages, so oversized or
unsupported files are rejected consistently across all endpoints. The nginx/Caddy request-body
cap is the outer backstop; this layer produces the user-facing error and bounds a single file.
"""
import base64
import binascii
import re
import struct

from fastapi import HTTPException

# Maximum decoded size of a single uploaded file.
MAX_UPLOAD_BYTES = 5 * 1024 * 1024  # 5 MB

IMAGE_TYPES = ("data:image/jpeg", "data:image/jpg", "data:image/png", "data:image/webp")
IMAGE_PDF_TYPES = IMAGE_TYPES + ("data:application/pdf",)

_ALLOWED_MSG = {
    IMAGE_TYPES: "Allowed: JPG, JPEG, PNG, WEBP.",
    IMAGE_PDF_TYPES: "Allowed: JPG, JPEG, PNG, WEBP, PDF.",
}


def _decoded_len(data_url: str) -> int:
    """Approximate decoded byte length of a data URL's base64 payload (no full decode)."""
    i = data_url.find(",")
    b64 = data_url[i + 1:] if i != -1 else data_url
    pad = b64[-2:].count("=")
    return max(0, (len(b64) * 3) // 4 - pad)


def validate_upload(value: str | None, *, allowed: tuple = IMAGE_TYPES, label: str = "file",
                    max_bytes: int = MAX_UPLOAD_BYTES) -> str | None:
    """Validate one optional data-URL upload and return it unchanged.

    Empty values and non-data-URL strings (e.g. an existing http URL) pass through untouched.
    A `data:` URL must match the `allowed` MIME whitelist and stay within `max_bytes` (decoded),
    otherwise a 400 with a clear message is raised.
    """
    if not value:
        return value
    head = value[:64].lower()
    if head.startswith("data:"):
        if not head.startswith(allowed):
            raise HTTPException(status_code=400,
                                detail=f"Unsupported {label} type. {_ALLOWED_MSG.get(allowed, '')}".strip())
        if _decoded_len(value) > max_bytes:
            raise HTTPException(status_code=400,
                                detail=f"{label[:1].upper() + label[1:]} is too large. "
                                       f"Maximum size is {max_bytes // (1024 * 1024)} MB.")
    return value


# ── Strict image content check ─────────────────────────────────────────────────────────────────
# `validate_upload` trusts the data URL's declared MIME type and lets any non-data-URL string pass
# through. That is right for the transaction flows it serves, and it is left exactly as it is. An
# image that is configured ONCE and then shown to every merchant routed to an account deserves a
# stricter gate, so this adds three checks on top of it — it never replaces or loosens it:
#
#   * the value MUST be a base64 data URL. A plain http(s) URL or a ``storage://`` reference would
#     otherwise be stored as-is, and a stored reference is later presigned — accepting one from a
#     request would let a caller point an account at any object in the bucket;
#   * the base64 must decode strictly;
#   * the decoded bytes must actually BE the declared image type (magic bytes), so a renamed HTML
#     or PDF file cannot travel under an image/png label.
_IMAGE_MAGIC = {
    "image/png": lambda b: b.startswith(b"\x89PNG\r\n\x1a\n"),
    "image/jpeg": lambda b: b.startswith(b"\xff\xd8\xff"),
    "image/jpg": lambda b: b.startswith(b"\xff\xd8\xff"),
    "image/webp": lambda b: len(b) >= 12 and b[:4] == b"RIFF" and b[8:12] == b"WEBP",
}


def validate_image_content(value: str | None, *, label: str = "image",
                           max_bytes: int = MAX_UPLOAD_BYTES) -> tuple[str, str, bytes]:
    """Validate one REQUIRED image upload by its declared type AND its actual bytes.

    Returns ``(data_url, content_type, raw_bytes)``. Raises a 400 on anything that is not a
    JPG/JPEG/PNG/WEBP data URL within ``max_bytes`` whose content matches its declared type.
    """
    if not value or not isinstance(value, str):
        raise HTTPException(status_code=400, detail=f"Select an {label} to upload.")
    if not value[:5].lower() == "data:":
        raise HTTPException(status_code=400,
                            detail=f"Unsupported {label}. Upload a JPG, JPEG, PNG or WEBP file.")
    # MIME whitelist + decoded size — the platform's standard rule, applied first and unchanged.
    validate_upload(value, allowed=IMAGE_TYPES, label=label, max_bytes=max_bytes)
    m = re.match(r"^data:([\w.+-]+/[\w.+-]+);base64,(.*)$", value, re.DOTALL | re.IGNORECASE)
    if not m:
        raise HTTPException(status_code=400, detail=f"The {label} could not be read.")
    content_type = m.group(1).lower()
    try:
        raw = base64.b64decode(m.group(2), validate=True)
    except (binascii.Error, ValueError):
        raise HTTPException(status_code=400, detail=f"The {label} could not be read.")
    if not raw:
        raise HTTPException(status_code=400, detail=f"The {label} is empty.")
    if len(raw) > max_bytes:
        raise HTTPException(status_code=400,
                            detail=f"{label[:1].upper() + label[1:]} is too large. "
                                   f"Maximum size is {max_bytes // (1024 * 1024)} MB.")
    check = _IMAGE_MAGIC.get(content_type)
    if check is None or not check(raw):
        raise HTTPException(status_code=400,
                            detail=f"The {label} content does not match its file type. "
                                   f"Upload a genuine JPG, JPEG, PNG or WEBP image.")
    return value, content_type, raw


# ── Decoder-backed proof validation (player Secure Payment submissions) ─────────────────────────
# A payment proof from an UNAUTHENTICATED player is shown to an Admin who decides on money from it,
# so neither the declared MIME type nor the magic bytes are enough: a file can carry a valid PNG
# header and still be garbage, truncated or something else. Images are therefore fully DECODED with
# Pillow, a trusted, widely-audited decoder, and must decode cleanly into the format they claim.
_DECODER_FORMATS = {
    "image/png": "PNG", "image/jpeg": "JPEG", "image/jpg": "JPEG", "image/webp": "WEBP",
}
# Bounds a decompression bomb: a tiny file that expands to gigabytes of pixels.
MAX_PROOF_PIXELS = 40_000_000
PROOF_DATA_URL = re.compile(r"^data:([\w.+-]+/[\w.+-]+);base64,(.*)$", re.DOTALL | re.IGNORECASE)


# Pillow reports some phone-camera JPEGs (a JPEG carrying extra frames) as ``MPO``. They are still
# ordinary JPEG files, so a declared ``image/jpeg`` may decode as either; every other declared
# type must decode as exactly itself.
_MAX_MPO_FRAMES = 8
_ACCEPTED_DECODED = {"PNG": {"PNG"}, "JPEG": {"JPEG", "MPO"}, "WEBP": {"WEBP"}}


def _decode_image_bytes(raw: bytes, expected_format: str) -> None:
    """Raise ValueError unless ``raw`` fully decodes as an image of ``expected_format``.

    Deliberately does NOT touch the process-wide warning filters (changing them is not thread-safe
    and this runs in a threadpool). The pixel bound below is enforced explicitly
    before any pixel is decoded, and Pillow itself raises ``DecompressionBombError`` for the
    extreme cases.
    """
    import io

    from PIL import Image, UnidentifiedImageError

    try:
        probe = Image.open(io.BytesIO(raw))
        if probe.format not in _ACCEPTED_DECODED.get(expected_format, {expected_format}):
            raise ValueError("format mismatch")
        width, height = probe.size
        if width < 1 or height < 1 or width * height > MAX_PROOF_PIXELS:
            raise ValueError("bad dimensions")
        if probe.format == "JPEG" and b"MPF\x00" in raw[:131072]:
            # A multi-picture index that Pillow could not parse (it silently falls back to a plain
            # JPEG): the file is a corrupt MPO, not an ordinary JPEG.
            raise ValueError("malformed MPO index")
        probe.verify()                                         # structural check (cheap)
        full = Image.open(io.BytesIO(raw))                     # verify() leaves the file unusable
        full.load()                                            # full pixel decode: catches truncation
        if full.format == "MPO":
            frames = getattr(full, "n_frames", 1)
            if not 1 <= frames <= _MAX_MPO_FRAMES:
                raise ValueError("bad MPO frame count")
            for index in range(1, frames):                     # every picture must decode too
                full.seek(index)
                if full.size[0] * full.size[1] > MAX_PROOF_PIXELS:
                    raise ValueError("bad dimensions")
                full.load()
    except (ValueError, UnidentifiedImageError, OSError, SyntaxError, EOFError, TypeError,
            struct.error, Image.DecompressionBombError) as exc:
        raise ValueError("undecodable image") from exc


def validate_proof_content(value: str | None, *, label: str = "screenshot",
                           max_bytes: int = MAX_UPLOAD_BYTES) -> str:
    """Validate ONE player proof by its actual content and return it unchanged.

    Accepts only a base64 data URL (never a plain URL or a ``storage://`` reference, which would
    otherwise be stored as-is and later presigned) holding a PNG / JPEG / WEBP that fully decodes
    as that format, or a PDF with a PDF header and end marker. Any other, corrupted, truncated,
    mislabelled or oversized file raises a 400 with a plain message. CPU-bound: call it off the
    event loop.
    """
    bad = HTTPException(status_code=400, detail=(
        f"The {label} is not a valid image. Upload a genuine JPG, PNG or WEBP photo, or a PDF."))
    if not value or not isinstance(value, str):
        raise HTTPException(status_code=400, detail=f"A payment {label} is required.")
    m = PROOF_DATA_URL.match(value)
    if not m:
        raise bad
    content_type = m.group(1).lower()
    if f"data:{content_type}" not in IMAGE_PDF_TYPES:
        raise HTTPException(status_code=400, detail=f"Unsupported {label} type. "
                                                    f"{_ALLOWED_MSG[IMAGE_PDF_TYPES]}")
    if _decoded_len(value) > max_bytes:
        raise HTTPException(status_code=400, detail=f"The {label} is too large. "
                                                    f"Maximum size is {max_bytes // (1024 * 1024)} MB.")
    try:
        raw = base64.b64decode(m.group(2), validate=True)
    except (binascii.Error, ValueError):
        raise bad
    if not raw or len(raw) > max_bytes:
        raise bad
    if content_type == "application/pdf":
        if not raw.startswith(b"%PDF-") or b"%%EOF" not in raw[-2048:]:
            raise bad
        return value
    try:
        _decode_image_bytes(raw, _DECODER_FORMATS[content_type])
    except ValueError:
        raise bad
    return value
