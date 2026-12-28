"""Run actual TCP loopback WebSockets, without a model, microphone or desktop."""
from __future__ import annotations

import json
import os
import queue
import selectors
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

from websockets.exceptions import ConnectionClosed, InvalidStatus
from websockets.sync.client import connect

from aif.realtime.client import open_connection, parse_command
from aif.realtime.transport import MAX_COMMAND, PATH, RealtimeServer, require_token
from aif.terminal.auth import TokenAuth


class FakeSession:
    def __init__(self):
        self.inbox = queue.Queue()
        self.outbox = queue.Queue()
        self.closed = threading.Event()
        self.close_count = 0
        self.outbox.put({"type": "ready"})

    def handle(self, message):
        self.inbox.put(message)
        if message["type"] == "ping":
            self.outbox.put({"type": "pong"})
        elif message["type"] == "stop":
            self.outbox.put({"type": "interrupted"})
        elif message["type"] == "fail":
            raise ValueError("private error details")

    def recv(self, timeout):
        try:
            return self.outbox.get(timeout=timeout)
        except queue.Empty:
            return None

    def close(self):
        self.close_count += 1
        self.closed.set()
        self.outbox.put(None)


class DuplexTransportTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.auth = TokenAuth(Path(tmp.name) / "api-token", enabled=False)
        self.token = self.auth.token()
        self.sessions = []

    def create_session(self):
        session = FakeSession()
        self.sessions.append(session)
        return session

    def start(self, **kwargs):
        self.server = RealtimeServer(self.create_session, require_token(self.auth),
                                     port=0, **kwargs).start()
        self.addCleanup(self.server.close)
        self.url = f"ws://127.0.0.1:{self.server.port}{PATH}"

    def login(self):
        ws = open_connection(self.server.port, self.auth.path)
        self.addCleanup(ws.close)
        self.assertEqual(json.loads(ws.recv(timeout=2)), {"type": "ready"})
        return ws, self.sessions[-1]

    def reject(self, status, headers, suffix=""):
        with self.assertRaises(InvalidStatus) as rejected:
            with connect(self.url + suffix, additional_headers=headers, proxy=None,
                         open_timeout=2, close_timeout=1):
                self.fail("Unexpected connection")
        self.assertEqual(rejected.exception.response.status_code, status)

    def test_requires_token_even_when_http_is_public(self):
        self.start()
        self.reject(401, {})
        self.reject(401, {"X-Clavis-Token": "incorrect"})
        self.reject(401, [("X-Clavis-Token", self.token)] * 2)
        self.reject(403, {"X-Clavis-Token": self.token, "Origin": "https://example.com"})
        self.reject(404, {"X-Clavis-Token": self.token}, "?other")
        self.assertFalse(self.sessions)
        self.login()

    def test_token_provider_error_is_closed_to_clients(self):
        self.auth.token = lambda: 1 / 0
        self.start()
        self.reject(401, {"X-Clavis-Token": self.token})
        self.assertFalse(self.sessions)

    def test_state_dir_token_and_unsolicited_events(self):
        self.start()
        from unittest.mock import patch
        with patch.dict(os.environ, {"CLAVIS_AGENT_STATE": str(self.auth.path.parent)}):
            with open_connection(self.server.port) as ws:
                self.assertEqual(json.loads(ws.recv(timeout=2))["type"], "ready")
                session = self.sessions[0]
                session.outbox.put({"type": "ui.delta", "seq": 1, "text": "你好"})
                self.assertEqual(json.loads(ws.recv(timeout=2))["text"], "你好")
                self.assertTrue(session.inbox.empty())

    def test_interrupt_does_not_require_an_answer(self):
        self.start()
        ws, session = self.login()
        ws.send('{"type":"text","text":"帮我看看"}')
        self.assertEqual(session.inbox.get(timeout=2)["text"], "帮我看看")
        # The model is still working. Events arrive without waiting for a reply.
        for i in range(20):
            session.outbox.put({"type": "partial", "seq": i})
        ws.send('{"type":"stop"}')
        self.assertEqual(session.inbox.get(timeout=2), {"type": "stop"})
        self.assertEqual([json.loads(ws.recv(timeout=2))["seq"] for _ in range(20)], list(range(20)))
        self.assertEqual(json.loads(ws.recv(timeout=2))["type"], "interrupted")

    def test_default_exclusive_session_and_disconnect_cleanup(self):
        self.start()
        ws, session = self.login()
        self.reject(503, {"X-Clavis-Token": self.token})
        self.assertEqual(len(self.sessions), 1)
        ws.close()
        self.assertTrue(session.closed.wait(2))
        self.assertTrue(self.server.close())
        self.assertTrue(self.server.close())
        self.assertEqual(session.close_count, 1)

    def test_connections_cannot_see_each_others_commands(self):
        self.start(max_connections=2)
        first, a = self.login()
        second, b = self.login()
        first.send('{"type":"text","text":"one"}')
        second.send('{"type":"text","text":"two"}')
        self.assertEqual(a.inbox.get(timeout=2)["text"], "one")
        self.assertEqual(b.inbox.get(timeout=2)["text"], "two")
        first.close()
        self.assertTrue(a.closed.wait(2))
        second.send('{"type":"ping"}')
        self.assertEqual(json.loads(second.recv(timeout=2))["type"], "pong")
        self.assertTrue(self.server.close())
        self.assertTrue(b.closed.is_set())

    def test_session_lifetime_and_port_reuse(self):
        self.start(lifetime=0.3)
        ws, session = self.login()
        with self.assertRaises(ConnectionClosed) as stopped:
            ws.recv(timeout=2)
        self.assertEqual(stopped.exception.rcvd.code, 1001)
        self.assertTrue(session.closed.wait(2))
        self.assertTrue(self.server.close())
        self.assertTrue(RealtimeServer(self.create_session, require_token(self.auth),
                                       port=self.server.port).start().close())

    def test_shutdown_during_active_turn(self):
        self.start()
        ws, session = self.login()
        ws.send('{"type":"text","text":"active"}')
        session.inbox.get(timeout=2)
        self.assertTrue(self.server.close())
        self.assertTrue(session.closed.is_set())
        with self.assertRaises(ConnectionClosed):
            ws.recv(timeout=2)

    def test_bad_messages_end_session_without_dispatch(self):
        for data, code in ((b"abc", 1003), ("{}", 1007), ("[]", 1007), ("{", 1007),
                           ('{"type":"text","x":NaN}', 1007), ("a" * (MAX_COMMAND + 1), 1009)):
            with self.subTest(code=code):
                self.start()
                ws, session = self.login()
                ws.send(data)
                with self.assertRaises(ConnectionClosed) as stopped:
                    ws.recv(timeout=2)
                self.assertEqual(stopped.exception.rcvd.code, code)
                self.assertTrue(session.closed.wait(2))
                self.assertTrue(session.inbox.empty())
                self.assertTrue(self.server.close())

    def test_session_failure_does_not_leak_details(self):
        self.start()
        ws, session = self.login()
        ws.send('{"type":"fail"}')
        with self.assertRaises(ConnectionClosed) as stopped:
            ws.recv(timeout=2)
        self.assertEqual(stopped.exception.rcvd.code, 1011)
        self.assertNotIn("private", stopped.exception.rcvd.reason)
        self.assertTrue(session.closed.wait(2))

    def test_bind_failure_surfaces_to_owner(self):
        self.start()
        other = RealtimeServer(self.create_session, require_token(self.auth), port=self.server.port)
        with self.assertRaises(OSError):
            other.start()
        self.assertFalse(other.close())

    def test_cli_over_loopback(self):
        self.start()
        env = dict(os.environ, CLAVIS_AGENT_STATE=str(self.auth.path.parent))
        with subprocess.Popen([sys.executable, "-m", "aif.realtime.client",
                               "--port", str(self.server.port)], env=env, text=True,
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE) as proc:
            try:
                with selectors.DefaultSelector() as poll:
                    poll.register(proc.stdout, selectors.EVENT_READ)
                    for msg, expected in (("", "ready"), ("/ping", "pong"), ("/stop", "interrupted")):
                        if msg:
                            print(msg, file=proc.stdin, flush=True)
                        self.assertTrue(poll.select(timeout=5))
                        self.assertEqual(json.loads(proc.stdout.readline())["type"], expected)
                    print("/quit", file=proc.stdin, flush=True)
                    self.assertEqual(proc.wait(timeout=3), 0)
            finally:
                if proc.poll() is None:
                    proc.kill()

    def test_cli_commands(self):
        self.assertEqual(parse_command(" 你好 "), {"type": "text", "text": "你好"})
        self.assertEqual(parse_command("/text /ping"), {"type": "text", "text": "/ping"})
        self.assertEqual(parse_command('/watch atspi "Test App" --screen'),
                         {"type": "watch", "backend": "atspi", "target": "Test App", "screen": True})
        self.assertFalse(parse_command("/watch qtquick settings")["screen"])
        for cmd in ("/watch", "/watch windows", "/watch windows --screen", "/watch --screen"):
            self.assertEqual(parse_command(cmd), {"type": "watch", "backend": "windows",
                                                  "target": "", "screen": "--screen" in cmd})
        for name in ("stop", "unwatch", "audio.start", "audio.stop", "ping"):
            self.assertEqual(parse_command("/" + name), {"type": name})
        self.assertEqual(parse_command('{"type":"note","x":9}')["x"], 9)
        for invalid in ("", "/watch foo xyz", "/bad", "{}"):
            with self.assertRaises(ValueError):
                parse_command(invalid)
