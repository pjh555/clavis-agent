from __future__ import annotations

import os
import socket
import socketserver
import tempfile
import threading
import unittest
from pathlib import Path

from aif.terminal.unix_server import UnixHttpServer, peer_uid
from aif.terminal.daemon_server import DaemonServers


class PeerCredentialTests(unittest.TestCase):
    def test_unix_socketpair_reports_uid(self):
        client, server = socket.socketpair()
        try:
            self.assertEqual(peer_uid(client), os.getuid())
            self.assertEqual(peer_uid(server), os.getuid())
        finally:
            client.close()
            server.close()

    def test_tcp_socket_has_no_unix_peer_credential(self):
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            self.assertIsNone(peer_uid(sock))
        finally:
            sock.close()

    def test_unix_server_sets_private_socket(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "agent.sock"
            server = UnixHttpServer(path, object, router=object())
            try:
                self.assertTrue(path.exists())
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            finally:
                server.server_close()
            self.assertFalse(path.exists())

    def test_server_refuses_to_replace_non_socket_path(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "agent.sock"
            path.write_text("keep", encoding="utf-8")
            with self.assertRaises(FileExistsError):
                UnixHttpServer(path, object, router=object())
            self.assertEqual(path.read_text(encoding="utf-8"), "keep")

    def test_server_does_not_steal_active_socket(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "agent.sock"
            first = UnixHttpServer(path, object, router=object())
            try:
                with self.assertRaises(OSError):
                    UnixHttpServer(path, object, router=object())
                self.assertTrue(path.exists())
            finally:
                first.server_close()

    def test_daemon_server_group_owns_unix_lifecycle(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "agent.sock"
            servers = DaemonServers(
                ("127.0.0.1", 0), path, object, router=object())
            self.assertTrue(servers.start_unix())
            first = servers.unix
            self.assertTrue(servers.start_unix())
            self.assertIs(servers.unix, first)
            self.assertTrue(path.exists())
            servers.close()
            servers.close()
            self.assertFalse(path.exists())

    def test_close_reports_inflight_tcp_unix_and_startup_work(self):
        active = {socket.AF_INET: threading.Event(), socket.AF_UNIX: threading.Event()}
        release = threading.Event()
        started = threading.Event()
        stopping = threading.Event()

        class Handler(socketserver.BaseRequestHandler):
            def handle(self):
                active[self.request.family].set()
                release.wait(5)

        def startup():
            started.set()
            release.wait(5)

        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "shutdown.sock"
            servers = DaemonServers(("127.0.0.1", 0), path, Handler, router=object(),
                                    stopping=stopping)
            self.assertTrue(servers.start_unix())
            tcp = threading.Thread(target=servers.serve_forever)
            tcp.start()
            try:
                self.assertTrue(servers.start_background(startup, name="test-startup"))
                self.assertTrue(started.wait(1))
                with socket.create_connection(servers.tcp.server_address, timeout=1), \
                        socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as unix:
                    unix.connect(str(path))
                    for event in active.values():
                        self.assertTrue(event.wait(1))
                    self.assertFalse(servers.close(timeout=0))
                    self.assertTrue(stopping.is_set())
                    self.assertFalse(servers.start_background(startup, name="late"))
            finally:
                release.set()
                self.assertTrue(servers.close(timeout=2))
                tcp.join(timeout=2)


if __name__ == "__main__":
    unittest.main()
