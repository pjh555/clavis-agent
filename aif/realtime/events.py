"""Ordered outbound events with explicit loss reporting and control priority."""
from __future__ import annotations

import json
import threading
from collections import deque


class Events:
    def __init__(self, session_id: str, *, capacity: int = 256, max_bytes: int = 4 << 20):
        self.session_id = session_id
        self._capacity, self._limit = capacity, max_bytes
        self._queue = deque()
        self._ready = threading.Condition()
        self._seq = self._size = 0
        self._closed = False

    def emit(self, kind: str, payload: dict, turn_id: str = "") -> None:
        # Size outside the lock so a large tree never blocks the microphone.
        size = len(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()) + 160
        if size > self._limit:
            kind, payload, size = "stream.gap", {"reason": "oversize"}, 256
        with self._ready:
            if self._closed:
                return
            self._seq += 1
            event = {**payload, "type": kind, "seq": self._seq, "session_id": self.session_id,
                     "turn_id": turn_id}
            if kind == "turn.cancelled":
                # Never deliver stale, queued speech or deltas after interruption.
                self._queue = deque((item, n) for item, n in self._queue
                                    if item["turn_id"] != turn_id or item["type"] == "turn.started")
                self._size = sum(n for _, n in self._queue)
            lost = 0
            while self._queue and (len(self._queue) >= self._capacity
                                   or self._size + size > self._limit):
                old, removed = self._queue.popleft()
                lost += 1 + old.get("dropped_before", 0)
                self._size -= removed
            if lost:
                # Consumers must request a fresh watch if delta continuity was lost.
                first = self._queue[0][0] if self._queue else event
                first["dropped_before"] = first.get("dropped_before", 0) + lost
            self._queue.append((event, size))
            self._size += size
            self._ready.notify()

    def recv(self, timeout: float) -> dict | None:
        with self._ready:
            self._ready.wait_for(lambda: self._closed or self._queue, timeout=timeout)
            if not self._queue:
                return None
            event, size = self._queue.popleft()
            self._size -= size
            return event

    def close(self) -> None:
        with self._ready:
            self._closed = True
            self._queue.clear()
            self._size = 0
            self._ready.notify_all()
