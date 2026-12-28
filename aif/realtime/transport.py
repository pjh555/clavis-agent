"""Local, authenticated duplex transport for live desktop sessions.

One reader feeds the session and one writer drains its event queue. Neither
waits for the other direction to finish a turn. The old HTTP and AIP servers
remain independent of this opt-in listener.
"""
from __future__ import annotations

import asyncio
import hmac
import json
import math
import threading
from concurrent.futures import Future
from http import HTTPStatus
from typing import Callable, Protocol

from websockets.asyncio.server import ServerConnection, serve
from websockets.exceptions import ConnectionClosed

from ..terminal.auth import TokenAuth

HOST = "127.0.0.1"
PATH = "/v1/realtime"
DEFAULT_PORT = 8766
MAX_COMMAND = 64 * 1024
MAX_EVENT = 8 * 1024 * 1024


class Session(Protocol):
    def handle(self, message: dict) -> None: ...
    def recv(self, timeout: float) -> dict | None: ...
    def close(self) -> bool | None: ...


def require_token(auth: TokenAuth) -> Callable[[str], bool]:
    """Require the daemon token even if HTTP token checks are disabled."""
    def authorize(token: str) -> bool:
        return bool(token) and hmac.compare_digest(token.encode(), auth.token().encode())
    return authorize


def _reject_nonfinite(value: str) -> None:
    raise ValueError("Non-finite JSON number")


def command(raw: str) -> dict:
    """Only JSON objects with a typed command may reach a live session."""
    message = json.loads(raw, parse_constant=_reject_nonfinite)
    if not isinstance(message, dict) or not isinstance(message.get("type"), str) or not message["type"]:
        raise ValueError("Expected a command object with type")
    return message


async def _read(ws: ServerConnection, session: Session) -> tuple[int, str]:
    async for raw in ws:
        if not isinstance(raw, str):
            return 1003, "JSON text only"
        try:
            message = command(raw)
        except (ValueError, RecursionError):
            return 1007, "Invalid command"
        await asyncio.to_thread(session.handle, message)
    return 1000, ""


async def _write(ws: ServerConnection, session: Session) -> tuple[int, str]:
    while True:
        event = await asyncio.to_thread(session.recv, 0.2)
        if event is None:
            continue
        raw = json.dumps(event, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        if len(raw.encode()) > MAX_EVENT:
            return 1009, "Event too large"
        # A non-reading peer cannot indefinitely retain desktop resources.
        async with asyncio.timeout(3):
            await ws.send(raw)


class RealtimeServer:
    """Own an asyncio loop in a background thread, one session per connection."""

    def __init__(self, factory: Callable[[], Session], authorize: Callable[[str], bool], *,
                 port: int = DEFAULT_PORT, max_connections: int = 1, lifetime: float = 3600.0):
        if type(port) is not int or not 0 <= port <= 65535:
            raise ValueError("Invalid realtime port")
        if type(max_connections) is not int or not 1 <= max_connections <= 16:
            raise ValueError("Expected 1 to 16 connections")
        if not math.isfinite(lifetime) or lifetime <= 0:
            raise ValueError("Expected a positive session lifetime")
        self.port = port
        self._factory = factory
        self._authorize = authorize
        self._limit = max_connections
        self._lifetime = lifetime
        self._active = 0
        self._ready: Future = Future()
        self._thread = threading.Thread(target=self._run, name="clavis-realtime", daemon=True)
        self._clean = True

    def _handshake(self, ws, request):
        if request.path != PATH:
            return ws.respond(HTTPStatus.NOT_FOUND, "Unknown endpoint\n")
        if "Origin" in request.headers:
            return ws.respond(HTTPStatus.FORBIDDEN, "Browser origins are not supported\n")
        tokens = request.headers.get_all("X-Clavis-Token")
        try:
            allowed = (len(tokens) == 1 and bool(tokens[0].strip())
                       and self._authorize(tokens[0]) is True)
        except Exception:
            allowed = False
        if not allowed:
            return ws.respond(HTTPStatus.UNAUTHORIZED, "Authentication required\n")
        if self._stopping.is_set() or max(self._active, len(ws.server.connections)) >= self._limit:
            return ws.respond(HTTPStatus.SERVICE_UNAVAILABLE, "Realtime session busy\n")
        return None

    async def _exchange(self, ws: ServerConnection, session: Session) -> tuple[int, str]:
        incoming = asyncio.create_task(_read(ws, session))
        outgoing = asyncio.create_task(_write(ws, session))
        shutdown = asyncio.create_task(self._stopping.wait())
        disconnect = asyncio.create_task(ws.wait_closed())
        tasks = (incoming, outgoing, shutdown, disconnect)
        try:
            done, _ = await asyncio.wait(tasks, timeout=self._lifetime,
                                         return_when=asyncio.FIRST_COMPLETED)
            if not done:
                return 1001, "Session expired"
            if shutdown in done:
                return 1001, "Server stopping"
            if disconnect in done:
                return 1000, ""
            return (incoming if incoming in done else outgoing).result()
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _connection(self, ws: ServerConnection) -> None:
        # Hold the slot through cleanup, even when the peer already disconnected.
        if self._stopping.is_set() or self._active >= self._limit:
            await ws.close(1013, "Session busy")
            return
        self._active += 1
        session = None
        try:
            session = await asyncio.to_thread(self._factory)
            code, reason = await self._exchange(ws, session)
        except ConnectionClosed:
            code, reason = 1000, ""
        except Exception:
            # Never forward a provider error, credentials, or desktop data in a close reason.
            code, reason = 1011, "Realtime session failed"
        finally:
            try:
                if session is not None and await asyncio.to_thread(session.close) is False:
                    self._clean = False
            except Exception:
                self._clean = False
            self._active -= 1
        await ws.close(code, reason)

    async def _serve(self) -> None:
        self._loop = asyncio.get_running_loop()
        self._stopping = asyncio.Event()
        async with serve(self._connection, HOST, self.port, process_request=self._handshake,
                         compression=None, server_header=None, max_size=MAX_COMMAND,
                         max_queue=8, open_timeout=3, close_timeout=1) as server:
            self.port = server.sockets[0].getsockname()[1]
            self._ready.set_result(None)
            await self._stopping.wait()

    def _run(self) -> None:
        try:
            asyncio.run(self._serve())
        except Exception as error:
            self._clean = False
            if not self._ready.done():
                self._ready.set_exception(error)

    def start(self) -> RealtimeServer:
        """Return once bound. Binding failures propagate to the caller."""
        self._thread.start()
        self._ready.result()
        return self

    def close(self, timeout: float = 5.0) -> bool:
        """Stop accepting commands, cancel all sessions and wait for cleanup."""
        if self._thread.is_alive() and self._ready.done():
            try:
                self._loop.call_soon_threadsafe(self._stopping.set)
            except RuntimeError:  # another caller already finished shutdown
                pass
            self._thread.join(timeout)
        return not self._thread.is_alive() and self._clean
