"""Loopback API authentication.

A per-user token file gates the HTTP surface when ``security.require_token`` is
true. The token is generated once (0600) and compared in constant time. Health
stays public so service managers can probe liveness.
"""
from __future__ import annotations

import hmac
import os
import secrets
from pathlib import Path
from typing import Callable, Mapping


class TokenAuth:
    def __init__(self, path: str | Path, *, enabled: bool | Callable[[], bool] = False):
        self.path = Path(path)
        self._enabled = enabled
        self._token = ""

    def enabled(self) -> bool:
        if callable(self._enabled):
            try:
                return bool(self._enabled())
            except Exception:
                return False
        return bool(self._enabled)

    def token(self) -> str:
        if self._token:
            return self._token
        try:
            value = self.path.read_text(encoding="utf-8").strip()
        except OSError:
            value = ""
        if not value:
            value = secrets.token_hex(32)
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                self.path.write_text(value + "\n", encoding="utf-8")
                os.chmod(self.path, 0o600)
            except OSError:
                pass
        self._token = value
        return value

    def authorized(self, headers: Mapping[str, str]) -> bool:
        if not self.enabled():
            return True
        expected = self.token()
        if not expected:
            return False
        value = str(headers.get("Authorization") or headers.get("authorization") or "")
        if value.lower().startswith("bearer "):
            value = value[7:].strip()
        else:
            value = str(headers.get("X-Clavis-Token") or "").strip()
        return bool(value) and hmac.compare_digest(value, expected)
