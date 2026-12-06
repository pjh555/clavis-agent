"""Transport abstraction for AIP commands.

The in-process transport is the default; the WebSocket transport is opt-in and
shares the same command/response semantics. No domain code imports either.
"""
from __future__ import annotations

import json
import threading
from typing import Any, Callable, Protocol


class AipTransport(Protocol):
    def send(self, command: dict[str, Any]) -> dict[str, Any]: ...
    def is_connected(self) -> bool: ...
    def close(self) -> None: ...


class InProcessTransport:
    """Direct dispatch inside one process (default daemon mode)."""

    def __init__(self, handler: Callable[[dict[str, Any]], dict[str, Any]]):
        self._handler = handler
        self._connected = True

    def send(self, command: dict[str, Any]) -> dict[str, Any]:
        if not self._connected:
            raise ConnectionError("transport is closed")
        result = self._handler(dict(command))
        return result if isinstance(result, dict) else {"ok": False, "error": "invalid result"}

    def is_connected(self) -> bool:
        return self._connected

    def close(self) -> None:
        self._connected = False


class LoopbackTransport(InProcessTransport):
    """Echo transport for local tests and loopback checks."""

    def __init__(self):
        self.commands: list[dict[str, Any]] = []
        super().__init__(self._handle)

    def _handle(self, command: dict[str, Any]) -> dict[str, Any]:
        self.commands.append(dict(command))
        return {"ok": True, "echo": dict(command)}

    @property
    def sent(self) -> list[dict[str, Any]]:
        return list(self.commands)


class WebSocketTransport:
    """Optional WebSocket transport; unused unless a URL is configured."""

    def __init__(self, url: str, *, timeout: float = 5.0):
        self.url = str(url)
        self.timeout = float(timeout)
        self._ws: Any = None
        self._lock = threading.RLock()

    def _ensure(self):
        if self._ws is None:
            from websockets.sync.client import connect
            self._ws = connect(self.url, open_timeout=self.timeout)
        return self._ws

    def send(self, command: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            ws = self._ensure()
            ws.send(json.dumps(command, ensure_ascii=False))
            raw = ws.recv(timeout=self.timeout)
        try:
            data = json.loads(raw)
        except (TypeError, ValueError):
            return {"ok": False, "error": "invalid AIP response"}
        return data if isinstance(data, dict) else {"ok": False, "error": "invalid AIP response"}

    def is_connected(self) -> bool:
        return self._ws is not None

    def close(self) -> None:
        with self._lock:
            if self._ws is not None:
                try:
                    self._ws.close()
                finally:
                    self._ws = None
