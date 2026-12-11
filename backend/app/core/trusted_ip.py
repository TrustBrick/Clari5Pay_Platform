"""Trusted-proxy-aware client IP extraction.

The request path is: Client → Caddy → Nginx → Uvicorn.

Caddy (the internet edge) already overwrites X-Forwarded-For with
``{http.request.remote.host}`` — a genuine client IP. This module adds defence-in-depth:
the ``TRUSTED_PROXIES`` setting lists CIDR ranges whose X-Forwarded-For we honour; a
request from an untrusted address has its ``request.client.host`` used directly (ignoring
any client-supplied header).

IPv4-mapped IPv6 addresses (``::ffff:a.b.c.d``) are normalized to plain IPv4 for
consistent comparison and storage.
"""
from __future__ import annotations

import ipaddress
import logging
from functools import lru_cache

from fastapi import Request

from app.core.config import settings

logger = logging.getLogger("clari5pay.trusted_ip")


@lru_cache(maxsize=1)
def _trusted_networks() -> list[ipaddress.IPv4Network | ipaddress.IPv6Network]:
    raw = (settings.TRUSTED_PROXIES or "").strip()
    if not raw:
        return []
    nets = []
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        try:
            nets.append(ipaddress.ip_network(part, strict=False))
        except ValueError:
            logger.warning("Invalid TRUSTED_PROXIES entry: %s", part)
    return nets


def normalize_ip(raw: str | None) -> str:
    """Normalize an IP string: strip IPv4-mapped IPv6 prefix, lowercase, strip zones."""
    if not raw:
        return ""
    raw = raw.strip()
    try:
        addr = ipaddress.ip_address(raw)
        if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped:
            return str(addr.ipv4_mapped)
        return str(addr)
    except ValueError:
        return raw.lower().strip()


def _is_trusted(ip_str: str) -> bool:
    try:
        addr = ipaddress.ip_address(ip_str)
    except ValueError:
        return False
    return any(addr in net for net in _trusted_networks())


def get_client_ip(request: Request | None) -> str:
    """Extract the real client IP, honouring X-Forwarded-For only from trusted proxies."""
    if request is None:
        return "unknown"
    peer = request.client.host if request.client else "unknown"
    if not _is_trusted(peer):
        return normalize_ip(peer)
    fwd = request.headers.get("x-forwarded-for")
    if fwd:
        parts = [p.strip() for p in fwd.split(",")]
        for candidate in reversed(parts):
            if not _is_trusted(candidate):
                return normalize_ip(candidate)
        return normalize_ip(parts[0])
    return normalize_ip(peer)
