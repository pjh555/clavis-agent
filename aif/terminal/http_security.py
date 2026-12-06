"""Security policy for the loopback HTTP terminal adapter."""
from __future__ import annotations

import ipaddress
from urllib.parse import urlsplit


def is_loopback_host(host: str) -> bool:
    normalized = str(host or "").strip().rstrip(".").lower()
    if normalized == "localhost":
        return True
    try:
        return ipaddress.ip_address(normalized).is_loopback
    except ValueError:
        return False


def is_trusted_origin(origin: str | None) -> bool:
    """Allow non-browser clients and browser origins hosted on loopback only."""
    if origin is None or not origin.strip():
        return True
    try:
        parsed = urlsplit(origin.strip())
        return parsed.scheme in ("http", "https") and is_loopback_host(parsed.hostname or "")
    except ValueError:
        return False
