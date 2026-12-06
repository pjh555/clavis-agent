"""Bounded cooperative worker pool for capability timeouts.

Handlers cannot be force-killed safely.  This pool bounds concurrency, stops
waiting at the requested timeout, and keeps a timed-out worker tracked until it
finishes so shutdown can join it.
"""
from __future__ import annotations

import contextvars
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable


@dataclass(frozen=True)
class WorkOutcome:
    value: Any = None
    error: BaseException | None = None
    timed_out: bool = False
    overloaded: bool = False

    @property
    def ok(self) -> bool:
        return not (self.timed_out or self.overloaded or self.error is not None)


class WorkerPool:
    def __init__(self, limit: int = 8):
        self.limit = max(1, int(limit))
        self._slots = threading.BoundedSemaphore(self.limit)
        self._lock = threading.Lock()
        self._active: dict[object, threading.Thread] = {}
        self._total = 0
        self._closed = False

    def run(self, fn: Callable[[], Any], timeout: float) -> WorkOutcome:
        token = object()
        box: dict[str, Any] = {}
        context = contextvars.copy_context()
        thread = threading.Thread(
            target=context.run, args=(self._invoke, token, fn, box),
            daemon=True)
        with self._lock:
            if self._closed or not self._slots.acquire(blocking=False):
                return WorkOutcome(overloaded=True)
            self._active[token] = thread
            try:
                thread.start()
            except BaseException:
                self._active.pop(token, None)
                self._slots.release()
                raise
            self._total += 1
        thread.join(max(0.0, float(timeout)))
        if thread.is_alive():
            return WorkOutcome(timed_out=True)
        if "error" in box:
            return WorkOutcome(error=box["error"])
        return WorkOutcome(value=box.get("value"))

    def _invoke(self, token: object, fn: Callable[[], Any],
                box: dict[str, Any]) -> None:
        try:
            box["value"] = fn()
        except BaseException as error:
            box["error"] = error
        finally:
            with self._lock:
                self._active.pop(token, None)
            self._slots.release()

    def stats(self) -> dict:
        with self._lock:
            return {"active": len(self._active), "limit": self.limit,
                    "total": self._total}

    def shutdown(self, timeout: float = 2.0) -> dict:
        deadline = time.monotonic() + max(0.0, float(timeout))
        with self._lock:
            self._closed = True
            threads = list(self._active.values())
        joined = 0
        for thread in threads:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            if thread.is_alive():
                thread.join(remaining)
            if not thread.is_alive():
                joined += 1
        with self._lock:
            active = len(self._active)
        return {"joined": joined, "active": active}
