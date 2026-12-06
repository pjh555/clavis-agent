"""Shared bounded-thread request handling for local HTTP listeners."""
from __future__ import annotations

import socketserver
import threading


class RequestDrain:
    """Track accepted requests and startup work across both listeners."""

    def __init__(self, stopping: threading.Event | None = None):
        self.stopping = stopping if stopping is not None else threading.Event()
        self._idle = threading.Condition()
        self._active = 0

    def enter(self) -> bool:
        with self._idle:
            if self.stopping.is_set():
                return False
            self._active += 1
            return True

    def leave(self) -> None:
        with self._idle:
            self._active -= 1
            if self._active == 0:
                self._idle.notify_all()

    def stop(self) -> None:
        with self._idle:
            self.stopping.set()

    def wait(self, timeout: float) -> bool:
        with self._idle:
            return self._idle.wait_for(lambda: self._active == 0, timeout)


class BoundedThreadingMixIn(socketserver.ThreadingMixIn):
    """Thread-per-request server with explicit admission backpressure."""

    daemon_threads = True
    max_concurrent_requests = 16

    def _init_request_limit(
            self, limit: int | None = None,
            request_slots: threading.BoundedSemaphore | None = None,
            drain: RequestDrain | None = None) -> None:
        maximum = max(1, int(limit or self.max_concurrent_requests))
        self._request_slots = request_slots or threading.BoundedSemaphore(maximum)
        self._drain = drain if drain is not None else RequestDrain()

    def process_request(self, request, client_address):
        slot = self._request_slots.acquire(blocking=False)
        if not slot or not self._drain.enter():
            if slot:
                self._request_slots.release()
            try:
                request.sendall(b"HTTP/1.1 503 Service Unavailable\r\n"
                                b"Content-Length: 0\r\nConnection: close\r\n\r\n")
            except OSError:
                pass
            finally:
                try:
                    request.close()
                except OSError:
                    pass
            return
        try:
            request.settimeout(5.0)
            super().process_request(request, client_address)
        except BaseException:
            self._drain.leave()
            self._request_slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._request_slots.release()
            self._drain.leave()
