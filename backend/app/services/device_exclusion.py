"""Merchant Device Exclusion — detect when a merchant opens their own secure payment link.

Defence-in-depth layer that compares a player-side visitor's browser fingerprint, device
profile and IP against registered merchant devices.

Two tiers of browser-side detection:

  1. **Full fingerprint hash** — includes browser-specific signals (userAgent). Matches the
     SAME browser (including incognito). Different browsers on the same machine produce
     different hashes. Match → BLOCK.

  2. **Device profile hash** — includes ONLY browser-independent signals: screen dimensions,
     CPU cores, GPU renderer, timezone, touch support. Matches across Chrome, Edge, Firefox
     on the SAME physical machine. Less unique (many devices share similar hardware), so a
     match alone is NOT sufficient. Combined with an IP match → ELEVATED risk signal for
     Admin review. This addresses the cross-browser gap without auto-blocking legitimate
     players on shared networks.

An IP-only match is a standard risk signal (logged and surfaced to Admins) but does NOT
automatically block — shared offices, household networks and mobile carriers commonly share
a public IP among unrelated people.

Limitations (documented by design):
  * Browser fingerprinting is probabilistic and can be evaded by clearing storage, VPNs,
    user-agent overrides, or deliberate spoofing.
  * The device profile hash is NOT a unique device identifier. Many laptops with the same
    GPU, screen resolution, CPU count and timezone will produce the same hash. It is only
    meaningful when combined with an IP match.
  * Public IPs can be shared (NAT, carrier-grade NAT, corporate egress, VPN exit nodes).
  * This is NOT a guaranteed physical-device identifier — it is an additional risk signal
    layered on top of the existing device-binding cookie (``md_reg``).
"""
from __future__ import annotations

import hashlib
import logging
from dataclasses import dataclass
from datetime import datetime
from typing import Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.trusted_ip import normalize_ip
from app.models.models import MerchantDeviceFingerprint, User, UserRole

logger = logging.getLogger("clari5pay.device_exclusion")


@dataclass
class ExclusionResult:
    blocked: bool
    reason: str
    fingerprint_match: bool
    ip_match: bool
    matched_merchant_id: Optional[int] = None
    fingerprint_missing: bool = False
    device_profile_match: bool = False


async def register_device(
    db: AsyncSession, *, merchant: User, fingerprint_hash: str,
    ip: str, user_agent: Optional[str] = None,
    device_profile_hash: Optional[str] = None,
) -> MerchantDeviceFingerprint:
    """Record or update a merchant's device fingerprint + device profile + IP on login."""
    ip_norm = normalize_ip(ip)
    fp_hash = _normalize_hash(fingerprint_hash)
    dp_hash = _normalize_hash(device_profile_hash or "")
    dp_hash = dp_hash if dp_hash and dp_hash != _EMPTY_HASH else None
    existing = (await db.execute(
        select(MerchantDeviceFingerprint).where(
            MerchantDeviceFingerprint.merchant_id == merchant.id,
            MerchantDeviceFingerprint.fingerprint_hash == fp_hash,
        )
    )).scalar_one_or_none()
    now = datetime.utcnow()
    if existing:
        existing.last_seen_at = now
        existing.ip_address = ip
        existing.ip_normalized = ip_norm
        if dp_hash:
            existing.device_profile_hash = dp_hash
        if user_agent:
            existing.user_agent = user_agent
        return existing
    rec = MerchantDeviceFingerprint(
        merchant_id=merchant.id,
        fingerprint_hash=fp_hash,
        device_profile_hash=dp_hash,
        ip_address=ip,
        ip_normalized=ip_norm,
        user_agent=user_agent,
        first_seen_at=now,
        last_seen_at=now,
        registered_at=now,
    )
    db.add(rec)
    return rec


async def register_ip(
    db: AsyncSession, *, merchant: User, ip: str, user_agent: Optional[str] = None,
) -> None:
    """Record a merchant IP without a fingerprint (fallback when no fingerprint is sent)."""
    ip_norm = normalize_ip(ip)
    if not ip_norm or ip_norm == "unknown":
        return
    existing = (await db.execute(
        select(MerchantDeviceFingerprint).where(
            MerchantDeviceFingerprint.merchant_id == merchant.id,
            MerchantDeviceFingerprint.ip_normalized == ip_norm,
        ).limit(1)
    )).scalar_one_or_none()
    now = datetime.utcnow()
    if existing:
        existing.last_seen_at = now
        return
    db.add(MerchantDeviceFingerprint(
        merchant_id=merchant.id,
        fingerprint_hash=_placeholder_hash(ip_norm),
        ip_address=ip,
        ip_normalized=ip_norm,
        user_agent=user_agent,
        first_seen_at=now,
        last_seen_at=now,
        registered_at=now,
    ))


async def check_visitor(
    db: AsyncSession, *, fingerprint_hash: Optional[str], ip: str,
    session_merchant_id: int, device_profile_hash: Optional[str] = None,
) -> ExclusionResult:
    """Check whether a player-side visitor matches a registered merchant device.

    Rules (checked in order):
      1. Full fingerprint hash match against ANY merchant → BLOCK.
      2. Device profile hash match + IP match against owning merchant → ELEVATED risk signal
         (cross-browser detection: same hardware + same network, different browser). NOT a
         block — the device profile is not unique enough to guarantee device identity.
      3. IP-only match + missing fingerprint → ELEVATED risk (stripped header evasion).
      4. IP-only match → standard risk signal (shared network). NOT a block.
      5. No match → ALLOW.
    """
    if not settings.DEVICE_EXCLUSION_ENABLED:
        return ExclusionResult(blocked=False, reason="feature_disabled",
                               fingerprint_match=False, ip_match=False)

    ip_norm = normalize_ip(ip)
    fp_hash = _normalize_hash(fingerprint_hash or "")
    fp_present = bool(fp_hash) and fp_hash != _EMPTY_HASH
    dp_hash = _normalize_hash(device_profile_hash or "")
    dp_present = bool(dp_hash) and dp_hash != _EMPTY_HASH

    # 1. Full fingerprint match (strongest signal — same browser).
    if fp_present:
        fp_rows = (await db.execute(
            select(MerchantDeviceFingerprint).where(
                MerchantDeviceFingerprint.fingerprint_hash == fp_hash,
            )
        )).scalars().all()
        if fp_rows:
            matched = fp_rows[0]
            logger.warning(
                "Device exclusion BLOCKED: fingerprint match merchant_id=%s "
                "for session merchant_id=%s ip=%s",
                matched.merchant_id, session_merchant_id, ip_norm,
            )
            return ExclusionResult(
                blocked=True,
                reason="fingerprint_match",
                fingerprint_match=True,
                ip_match=any(r.ip_normalized == ip_norm for r in fp_rows),
                matched_merchant_id=matched.merchant_id,
            )

    # 2. Device profile match + IP match (cross-browser detection on same machine + network).
    if dp_present and ip_norm and ip_norm != "unknown":
        dp_rows = (await db.execute(
            select(MerchantDeviceFingerprint).where(
                MerchantDeviceFingerprint.device_profile_hash == dp_hash,
                MerchantDeviceFingerprint.ip_normalized == ip_norm,
                MerchantDeviceFingerprint.merchant_id == session_merchant_id,
            ).limit(1)
        )).scalar_one_or_none()
        if dp_rows:
            logger.warning(
                "Device exclusion ELEVATED risk: device profile + IP match "
                "merchant_id=%s ip=%s (cross-browser detection, different browser "
                "on same hardware + network)",
                session_merchant_id, ip_norm,
            )
            return ExclusionResult(
                blocked=False,
                reason="device_profile_ip_match",
                fingerprint_match=False,
                ip_match=True,
                matched_merchant_id=session_merchant_id,
                device_profile_match=True,
            )

    # 3. IP match — risk signal, not a block.
    if ip_norm and ip_norm != "unknown":
        ip_row = (await db.execute(
            select(MerchantDeviceFingerprint).where(
                MerchantDeviceFingerprint.ip_normalized == ip_norm,
                MerchantDeviceFingerprint.merchant_id == session_merchant_id,
            ).limit(1)
        )).scalar_one_or_none()
        if ip_row:
            if not fp_present:
                logger.warning(
                    "Device exclusion ELEVATED risk: merchant_id=%s ip=%s "
                    "fingerprint MISSING (possible header stripping)",
                    session_merchant_id, ip_norm,
                )
                return ExclusionResult(
                    blocked=False,
                    reason="ip_match_no_fingerprint",
                    fingerprint_match=False,
                    ip_match=True,
                    matched_merchant_id=session_merchant_id,
                    fingerprint_missing=True,
                )
            logger.info(
                "Device exclusion IP risk signal: merchant_id=%s ip=%s (not blocking)",
                session_merchant_id, ip_norm,
            )
            return ExclusionResult(
                blocked=False,
                reason="ip_risk_signal",
                fingerprint_match=False,
                ip_match=True,
                matched_merchant_id=session_merchant_id,
            )

    # 4. No match, but flag if fingerprint was absent (for audit completeness).
    if not fp_present:
        logger.info(
            "Device exclusion: no match, fingerprint absent for session merchant_id=%s ip=%s",
            session_merchant_id, ip_norm,
        )
        return ExclusionResult(blocked=False, reason="no_match",
                               fingerprint_match=False, ip_match=False,
                               fingerprint_missing=True)

    return ExclusionResult(blocked=False, reason="no_match",
                           fingerprint_match=False, ip_match=False)


def hash_fingerprint(raw_components: str) -> str:
    """SHA-256 hash of the raw fingerprint string. Only the hash is stored."""
    return hashlib.sha256((raw_components or "").encode("utf-8")).hexdigest()


def _normalize_hash(h: str) -> str:
    return (h or "").strip().lower()


_EMPTY_HASH = hashlib.sha256(b"").hexdigest()


def _placeholder_hash(ip: str) -> str:
    """A deterministic hash for IP-only records (no browser fingerprint)."""
    return hashlib.sha256(f"__ip_only__{ip}".encode("utf-8")).hexdigest()
