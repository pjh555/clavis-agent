"""HTTP request handler factory for the loopback Agent server."""
from __future__ import annotations

import json
import os
import urllib.parse
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler
from typing import Any

from .http_router import StreamResponse


@dataclass(frozen=True)
class HttpHandlerDependencies:
    auth: Any
    event_logger: Any
    api_version: str
    max_body: int
    trusted_origin: Callable[[str | None], bool]
    peer_uid: Callable[[Any], int | None]


def make_http_handler(deps: HttpHandlerDependencies) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        server_version = "ClavisAgent/1"

        def _request_id(self) -> str:
            value = getattr(self, "_rid", "")
            if not value:
                value = uuid.uuid4().hex[:16]
                self._rid = value
            return value

        def handle_one_request(self):
            try:
                super().handle_one_request()
            except (BrokenPipeError, ConnectionResetError):
                self.close_connection = True

        def log_message(self, fmt, *args):
            deps.event_logger.emit(
                "info", "http", fmt % args,
                request_id=(self._request_id() if hasattr(self, "_request_id")
                            else ""))

        def _headers(self, status=200,
                     content_type="application/json; charset=utf-8",
                     extra_headers=None):
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            origin = self.headers.get("Origin")
            if origin and deps.trusted_origin(origin):
                self.send_header("Access-Control-Allow-Origin", origin)
                self.send_header("Vary", "Origin")
            self.send_header("Access-Control-Allow-Headers", "Content-Type")
            self.send_header("Access-Control-Allow-Methods",
                             "GET, POST, DELETE, OPTIONS")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Request-Id", self._request_id())
            self.send_header("X-Clavis-Api-Version", deps.api_version)
            for name, value in (extra_headers or {}).items():
                self.send_header(str(name), str(value))
            self.end_headers()

        def _json(self, status, value, headers=None):
            self._headers(status, extra_headers=headers)
            self.wfile.write(json.dumps(value, ensure_ascii=False).encode("utf-8"))

        def _body(self):
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                length = 0
            if length <= 0 or length > deps.max_body:
                return {}
            try:
                value = json.loads(self.rfile.read(length).decode("utf-8"))
                return value if isinstance(value, dict) else {}
            except (ValueError, UnicodeDecodeError):
                return {}

        def _peer_is_trusted(self) -> bool:
            try:
                uid = deps.peer_uid(self.request)
                return uid is not None and uid == os.getuid()
            except Exception:
                return False

        def _reject_unauthorized(self) -> bool:
            if (self.command == "OPTIONS"
                    or (self.command in ("GET", "HEAD")
                        and urllib.parse.urlsplit(self.path).path == "/health")):
                return False
            if self._peer_is_trusted() or deps.auth.authorized(self.headers):
                return False
            self._json(401, {"ok": False, "error": "unauthorized"})
            return True

        def _reject_untrusted_origin(self) -> bool:
            if deps.trusted_origin(self.headers.get("Origin")):
                return False
            self._json(403, {"ok": False, "error": "untrusted request origin"})
            return True

        def _dispatch_route(self) -> bool:
            try:
                response = self.server.router.dispatch(
                    self.command, self.path, dict(self.headers), self._body)
            except (BrokenPipeError, ConnectionResetError):
                self.close_connection = True
                return True
            except Exception as error:
                deps.event_logger.emit(
                    "error", "http",
                    f"route exception: {type(error).__name__}: {error}",
                    request_id=self._request_id())
                try:
                    self._json(500, {"ok": False, "error": "内部错误",
                                     "request_id": self._request_id()})
                except (BrokenPipeError, ConnectionResetError):
                    self.close_connection = True
                return True
            if response is None:
                return False
            if isinstance(response.body, StreamResponse):
                stream = response.body
                extra = {**response.headers, **dict(stream.headers or {})}
                content_type = extra.pop(
                    "Content-Type", "text/event-stream; charset=utf-8")
                extra.pop("Cache-Control", None)
                self._headers(response.status, content_type=content_type,
                              extra_headers=extra)
                if stream.write:
                    stream.write(self.wfile.write)
                return True
            self._json(response.status, response.body, response.headers)
            return True

        def do_OPTIONS(self):
            if self._reject_unauthorized():
                return
            if self._reject_untrusted_origin():
                return
            self._headers(204)

        def do_DELETE(self):
            if self._reject_unauthorized():
                return
            if self._reject_untrusted_origin():
                return
            if self._dispatch_route():
                return
            self._json(404, {"error": "not found"})

        def do_GET(self):
            if self._reject_unauthorized():
                return
            if self._reject_untrusted_origin():
                return
            if self._dispatch_route():
                return
            self._json(404, {"error": "not found"})

        def do_POST(self):
            if self._reject_unauthorized():
                return
            if self._reject_untrusted_origin():
                return
            if self._dispatch_route():
                return
            self._json(404, {"error": "not found"})

    return Handler
