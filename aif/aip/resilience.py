"""Heartbeat, reconnect backoff and timeout primitives for AIP transports."""
from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any


@dataclass
class Heartbeat:
    interval: float = 30.0
    max_misses: int = 3
    last_seen: float = 0.0
    misses: int = 0

    def observe(self, now: float) -> None:
        self.last_seen = float(now)
        self.misses = 0

    def check(self, now: float) -> bool:
        """Return True while the peer is considered alive."""
        if float(now) - self.last_seen >= self.interval:
            self.misses += 1
            self.last_seen = float(now)
        return self.misses < max(1, self.max_misses)


@dataclass
class ReconnectPolicy:
    base_delay: float = 0.5
    max_delay: float = 30.0
    attempts: int = 0

    def next_delay(self) -> float:
        delay = min(max(0.01, self.base_delay) * (2 ** self.attempts),
                    max(0.01, self.max_delay))
        self.attempts += 1
        return delay

    def reset(self) -> None:
        self.attempts = 0


@dataclass
class TimeoutPolicy:
    seconds: float = 5.0

    def expired(self, started: float, now: float) -> bool:
        return float(now) - float(started) > max(0.01, self.seconds)


class AipSupervisor:
    """Wrap a transport factory with heartbeat, reconnect and timeout checks."""

    def __init__(self, factory: Callable[[], Any], *,
                 heartbeat: Heartbeat | None = None,
                 reconnect: ReconnectPolicy | None = None,
                 timeout: TimeoutPolicy | None = None,
                 clock=time.time):
        self.factory = factory
        self.heartbeat = heartbeat or Heartbeat()
        self.reconnect = reconnect or ReconnectPolicy()
        self.timeout = timeout or TimeoutPolicy()
        self.clock = clock
        self.transport = factory()
        self.last_delay = 0.0

    def send(self, command: dict[str, Any]) -> dict[str, Any]:
        started = float(self.clock())
        try:
            result = self.transport.send(dict(command))
        except Exception as error:
            close = getattr(self.transport, "close", None)
            if callable(close):
                close()
            self.last_delay = self.reconnect.next_delay()
            self.transport = self.factory()
            return {"ok": False, "error": str(error),
                    "retry_after": self.last_delay}
        if self.timeout.expired(started, float(self.clock())):
            return {"ok": False, "error": "AIP 请求超时"}
        self.heartbeat.observe(float(self.clock()))
        self.reconnect.reset()
        return result if isinstance(result, dict) else {"ok": False, "error": "invalid result"}

    def close(self) -> None:
        close = getattr(self.transport, "close", None)
        if callable(close):
            close()
