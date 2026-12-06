"""Secret redaction for durable audit, trace and operation records.

The redactor is deliberately conservative: it removes values whose *key*
announces a credential, plus well-known token shapes anywhere in text.  It
never rewrites the surrounding JSON structure beyond replacing leaves and
truncating long strings, so audit records stay readable and can still be
correlated through the separate arguments hash.

Levels:
    off       - leave values untouched (debug only)
    standard  - credential shapes and sensitive keys (default)
    strict    - additionally redact long hex/base64-looking runs
"""
from __future__ import annotations

import os
import re
from typing import Any, Mapping

REDACTED = "[REDACTED]"
DEFAULT_LEVEL = "standard"
_LEVELS = frozenset(("off", "standard", "strict"))

_LEVEL = os.environ.get("CLAVIS_REDACTION", DEFAULT_LEVEL).strip().lower()
if _LEVEL not in _LEVELS:
    _LEVEL = DEFAULT_LEVEL


def set_level(value: str | None) -> str:
    """Set the process-wide redaction level and return the effective value."""
    global _LEVEL
    candidate = str(value or "").strip().lower()
    if candidate not in _LEVELS:
        candidate = DEFAULT_LEVEL
    _LEVEL = candidate
    return _LEVEL


def level() -> str:
    return _LEVEL


_SENSITIVE_KEY = re.compile(
    r"(?i)^(?:"
    r"api[_-]?key|apikey|token|access[_-]?token|refresh[_-]?token|id[_-]?token|"
    r"secret|client[_-]?secret|password|passwd|authorization|cookie|set-cookie|"
    r"private[_-]?key|access[_-]?key|credential|credentials|session[_-]?key|"
    r"master[_-]?key|auth[_-]?token"
    r")$"
)

_PRIVATE_KEY = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?-----END [A-Z0-9 ]*PRIVATE KEY-----",
    re.S,
)
_API_KEY = re.compile(
    r"\b(?:sk|rk|pk|ghp|gho|ghu|ghs|xox[baprs])-[A-Za-z0-9_\-]{12,}\b"
)
_BEARER = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=\-]{8,}")
_URL_USERINFO = re.compile(r"(?i)\b(https?://)([^/\s:@]+):([^/\s@]+)@")
_QUERY_SECRET = re.compile(
    r"(?i)([?&](?:token|key|secret|password|passwd|sig|signature|auth|"
    r"access_token|api_key)=)[^&\s#]+"
)
_KEY_VALUE = re.compile(
    r"(?i)\b(api[_-]?key|apikey|token|secret|password|passwd|authorization|"
    r"cookie|client[_-]?secret|refresh[_-]?token|access[_-]?token)\b"
    r"\s*[:=]\s*([^\s,;'\"}\]]{3,})"
)
_PASSWORD_IS = re.compile(
    r"(?i)\b(password|passwd|token|secret)\s+(?:is|was)\s+([^\s,;]{3,})"
)
_STRICT_HEX = re.compile(r"\b[A-Fa-f0-9]{32,}\b")
_STRICT_B64 = re.compile(r"\b[A-Za-z0-9+/=_-]{48,}\b")

MAX_STRING = 2_000
MAX_DEPTH = 8


def _truncate(text: str, limit: int = MAX_STRING) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + f"…[truncated {len(text) - limit} chars]"


def redact_text(value: Any, *, redaction: str | None = None) -> str:
    """Return text with credential-shaped substrings replaced."""
    text = str(value or "")
    active = redaction if redaction in _LEVELS else level()
    if active == "off" or not text:
        return text
    text = _PRIVATE_KEY.sub("[REDACTED_PRIVATE_KEY]", text)
    text = _API_KEY.sub(REDACTED, text)
    text = _BEARER.sub("Bearer " + REDACTED, text)
    text = _URL_USERINFO.sub(r"\1[REDACTED]@", text)
    text = _QUERY_SECRET.sub(lambda match: match.group(1) + REDACTED, text)
    text = _KEY_VALUE.sub(
        lambda match: match.group(1) + "=" + REDACTED, text)
    text = _PASSWORD_IS.sub(
        lambda match: match.group(1) + "=" + REDACTED, text)
    if active == "strict":
        text = _STRICT_HEX.sub(REDACTED, text)
        text = _STRICT_B64.sub(REDACTED, text)
    return text


def redact_value(value: Any, *, key: str = "", redaction: str | None = None,
                 max_depth: int = MAX_DEPTH,
                 max_string: int = MAX_STRING) -> Any:
    """Recursively redact a JSON-like value without changing its shape.

    Sensitive keys replace the whole value.  Strings are pattern-redacted and
    truncated.  Bytes are never persisted; only their length is retained.
    """
    active = redaction if redaction in _LEVELS else level()
    if active == "off":
        return value
    return _redact_value(value, key=key, active=active, max_depth=max_depth,
                         max_string=max_string, depth=0, seen=set())


def _redact_value(value: Any, *, key: str, active: str, max_depth: int,
                  max_string: int, depth: int, seen: set[int]) -> Any:
    if _SENSITIVE_KEY.match(str(key or "")) and value not in (None, "", False):
        return REDACTED
    if depth >= max_depth:
        return "[TRUNCATED_DEPTH]"
    if isinstance(value, Mapping):
        marker = id(value)
        if marker in seen:
            return "[CYCLE]"
        seen.add(marker)
        try:
            return {
                str(item_key): _redact_value(
                    item_value, key=str(item_key), active=active,
                    max_depth=max_depth, max_string=max_string,
                    depth=depth + 1, seen=seen)
                for item_key, item_value in value.items()
            }
        finally:
            seen.discard(marker)
    if isinstance(value, (list, tuple, set, frozenset)):
        marker = id(value)
        if marker in seen:
            return "[CYCLE]"
        seen.add(marker)
        try:
            items = list(value)
            return [
                _redact_value(item, key="", active=active,
                              max_depth=max_depth, max_string=max_string,
                              depth=depth + 1, seen=seen)
                for item in items
            ]
        finally:
            seen.discard(marker)
    if isinstance(value, str):
        return _truncate(redact_text(value, redaction=active), max_string)
    if isinstance(value, (bytes, bytearray, memoryview)):
        return f"[bytes {len(bytes(value))}]"
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    return _truncate(redact_text(value, redaction=active), max_string)


def redact_mapping(value: Mapping[str, Any] | None, *,
                   redaction: str | None = None) -> dict[str, Any]:
    """Convenience wrapper for audit/detail payloads."""
    result = redact_value(dict(value or {}), redaction=redaction)
    return result if isinstance(result, dict) else {}
