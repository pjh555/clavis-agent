"""HTTP listener ownership extracted from the daemon composition script."""
from __future__ import annotations

import threading
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable

from .request_limit import BoundedThreadingMixIn, RequestDrain
from .unix_server import UnixHttpServer


class AgentHttpServer(BoundedThreadingMixIn, ThreadingHTTPServer):
    def __init__(self, address, handler: Any, *, router: Any,
                 max_concurrent_requests: int = 16,
                 request_slots: threading.BoundedSemaphore | None = None,
                 drain: RequestDrain | None = None):
        self.router = router
        self._init_request_limit(max_concurrent_requests, request_slots, drain)
        super().__init__(address, handler)


class DaemonServers:
    """Own the primary TCP listener and optional Unix listener as one unit."""

    def __init__(self, address, unix_path: str | Path, handler: Any, *, router: Any,
                 max_concurrent_requests: int = 16,
                 stopping: threading.Event | None = None):
        self._drain = RequestDrain(stopping)
        self._request_slots = threading.BoundedSemaphore(
            max(1, int(max_concurrent_requests)))
        self.tcp = AgentHttpServer(
            address, handler, router=router,
            max_concurrent_requests=max_concurrent_requests,
            request_slots=self._request_slots, drain=self._drain)
        self.unix_path = Path(unix_path)
        self.handler = handler
        self.router = router
        self.max_concurrent_requests = max_concurrent_requests
        self._lock = threading.RLock()
        self._closed = False
        self.unix: UnixHttpServer | None = None
        self.unix_error: Exception | None = None
        self._serve_ident = 0
        self._serving = False

    def start_unix(self) -> bool:
        with self._lock:
            if self._closed:
                self.unix_error = RuntimeError("daemon servers are closed")
                return False
            if self.unix is not None:
                return True
            server = None
            try:
                server = UnixHttpServer(
                    self.unix_path, self.handler, router=self.router,
                    max_concurrent_requests=self.max_concurrent_requests,
                    request_slots=self._request_slots, drain=self._drain)
                thread = threading.Thread(
                    target=server.serve_forever, name="clavis-agent-unix",
                    daemon=True)
                thread.start()
                self.unix = server
                self.unix_error = None
                return True
            except Exception as error:
                if server is not None:
                    server.server_close()
                self.unix_error = error
                return False

    def serve_forever(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._serve_ident = threading.get_ident()
            self._serving = True
        try:
            self.tcp.serve_forever()
        finally:
            self._serving = False

    def start_background(self, run: Callable[[], None], *, name: str) -> bool:
        if not self._drain.enter():
            return False

        def invoke():
            try:
                run()
            finally:
                self._drain.leave()

        try:
            threading.Thread(target=invoke, name=name, daemon=True).start()
        except BaseException:
            self._drain.leave()
            raise
        return True

    def close(self, *, timeout: float = 6.0) -> bool:
        self._drain.stop()
        with self._lock:
            if not self._closed:
                self._closed = True
                if self.unix is not None:
                    self.unix.shutdown()
                    self.unix.server_close()
                    self.unix = None
                if self._serving and threading.get_ident() != self._serve_ident:
                    self.tcp.shutdown()
                self.tcp.server_close()
        return self._drain.wait(timeout)
