from __future__ import annotations

import os
import sys
import tempfile
import textwrap
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from aif.sandbox import BwrapSandbox, SandboxManager
from aif.terminal.mcp_runtime import McpRuntime


class McpRuntimeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.script = self.root / "fake_mcp.py"
        self.script.write_text(textwrap.dedent("""
            import json
            import sys

            for line in sys.stdin:
                message = json.loads(line)
                method = message.get("method")
                if method == "initialize":
                    result = {"protocolVersion": "2025-03-26",
                              "capabilities": {"tools": {}},
                              "serverInfo": {"name": "fake", "version": "1"}}
                elif method == "tools/list":
                    result = {"tools": [{
                        "name": "echo",
                        "description": "Echo text",
                        "inputSchema": {"type": "object", "properties": {
                            "text": {"type": "string"}}}}]}
                elif method == "tools/call":
                    params = message.get("params") or {}
                    arguments = params.get("arguments") or {}
                    result = {"content": [{"type": "text",
                                           "text": str(arguments.get("text") or "")}]}
                else:
                    result = {}
                if "id" in message:
                    print(json.dumps({"jsonrpc": "2.0", "id": message["id"],
                                      "result": result}), flush=True)
        """), encoding="utf-8")
        self.runtime = McpRuntime(self.root, tool_error=lambda error: {"ok": False, "error": error},
                                  web_ua="clavis-test")
        self.config = {"mcp": {"enabled": True, "servers": {"fake": {
            "command": sys.executable, "args": [str(self.script)],
            "enabled": True}}}}

    def tearDown(self):
        self.runtime.shutdown_all()
        self.temp.cleanup()

    def test_refresh_lists_tools_and_call_round_trips(self):
        state = self.runtime.refresh("fake", self.config)
        self.assertFalse(state["error"])
        self.assertEqual([tool["name"] for tool in state["tools"]], ["echo"])

        specs = self.runtime.all_tools(self.config, wait=2)
        self.assertEqual([spec["function"]["name"] for spec in specs],
                         ["mcp__fake__echo"])

        result = self.runtime.call_tool(
            self.config, "mcp__fake__echo", {"text": "hello"})
        self.assertTrue(result["ok"])
        self.assertEqual(result["output"], "hello")

    def test_disabled_server_is_not_listed(self):
        config = {"mcp": {"enabled": True, "servers": {"fake": {
            "command": sys.executable, "args": [str(self.script)],
            "enabled": False}}}}
        self.assertEqual(self.runtime.all_tools(config, wait=1), [])
        self.assertEqual(self.runtime.summary(config)[0]["state"], "disabled")

    def test_failed_handshake_reaps_unpublished_child(self):
        children = []
        original_spawn = self.runtime._spawn

        def spawn(*args):
            state = original_spawn(*args)
            children.append(state["proc"])
            return state

        with patch.object(self.runtime, "_spawn", side_effect=spawn), \
                patch.object(self.runtime, "_request", side_effect=RuntimeError("handshake failed")):
            state = self.runtime.refresh("fake", self.config)
        self.assertIn("handshake failed", state["error"])
        self.assertIsNotNone(children[0].poll())
        self.assertTrue(children[0].stdout.closed)

    def test_close_prevents_outstanding_refresh_from_publishing(self):
        entered, release = threading.Event(), threading.Event()
        initialized = []
        original_initialize = self.runtime._initialize

        def initialize(*args):
            info = original_initialize(*args)
            initialized.append(info["state"]["proc"])
            entered.set()
            release.wait(4)
            return info

        with patch.object(self.runtime, "_initialize", side_effect=initialize):
            worker = threading.Thread(target=self.runtime.refresh, args=("fake", self.config))
            worker.start()
            try:
                self.assertTrue(entered.wait(2))
                competing = self.runtime.refresh("fake", self.config)
                self.assertEqual(competing["tools"], [])
                self.assertFalse(self.runtime.close(timeout=0))
            finally:
                release.set()
                worker.join(2)
        self.assertFalse(worker.is_alive())
        self.assertTrue(self.runtime.close())
        self.assertEqual(len(initialized), 1)
        self.assertIsNotNone(initialized[0].poll())
        self.assertEqual(self.runtime.tools_payload(), [])


if __name__ == "__main__":
    unittest.main()

import http.server
import json


class _HttpMcpHandler(http.server.BaseHTTPRequestHandler):
    fail_once = False

    def log_message(self, *args):
        pass

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        message = json.loads(self.rfile.read(length) or b"{}")
        method = message.get("method")
        if method == "initialize" and type(self).fail_once:
            type(self).fail_once = False
            self.send_response(500)
            self.end_headers()
            return
        payload = None
        if method == "initialize":
            payload = {"protocolVersion": "2025-03-26",
                       "capabilities": {"tools": {}},
                       "serverInfo": {"name": "http", "version": "1"}}
        elif method == "tools/list":
            payload = {"tools": [{"name": "echo", "description": "Echo",
                                  "inputSchema": {"type": "object"}}]}
        elif method == "tools/call":
            params = message.get("params") or {}
            arguments = params.get("arguments") or {}
            payload = {"content": [{"type": "text",
                                    "text": str(arguments.get("text") or "")}]}
        if method == "notifications/initialized" or payload is None:
            self.send_response(202)
            self.end_headers()
            return
        body = ("event: message\ndata: "
                + json.dumps({"jsonrpc": "2.0", "id": message.get("id"),
                              "result": payload}) + "\n\n").encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Mcp-Session-Id", "session-1")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class McpHttpTests(unittest.TestCase):
    def setUp(self):
        _HttpMcpHandler.fail_once = False
        self.server = http.server.ThreadingHTTPServer(
            ("127.0.0.1", 0), _HttpMcpHandler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.runtime = McpRuntime("/tmp", tool_error=lambda error: {"ok": False, "error": error},
                                  web_ua="clavis-test")
        self.config = {"mcp": {"enabled": True, "servers": {"http": {
            "url": f"http://127.0.0.1:{self.server.server_address[1]}/mcp",
            "enabled": True}}}}

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)

    def test_http_sse_transport_and_session(self):
        state = self.runtime.refresh("http", self.config)
        self.assertFalse(state["error"])
        self.assertEqual(state["session"], "session-1")
        self.assertEqual([tool["name"] for tool in state["tools"]], ["echo"])
        result = self.runtime.call_tool(
            self.config, "mcp__http__echo", {"text": "hello"})
        self.assertTrue(result["ok"])
        self.assertEqual(result["output"], "hello")

    def test_refresh_recovers_after_http_failure(self):
        _HttpMcpHandler.fail_once = True
        failed = self.runtime.refresh("http", self.config)
        self.assertTrue(failed["error"])
        recovered = self.runtime.refresh("http", self.config)
        self.assertFalse(recovered["error"])
        self.assertEqual([tool["name"] for tool in recovered["tools"]], ["echo"])


@unittest.skipUnless(BwrapSandbox().available(), "bubblewrap is not installed")
class McpSandboxTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.work = self.root / "work"
        self.work.mkdir()
        self.script = self.root / "sandbox_server.py"
        self.script.write_text(textwrap.dedent("""
            import json
            import os
            import pathlib
            import socket
            import sys

            cwd = pathlib.Path.cwd()
            (cwd / "env.txt").write_text(os.environ.get("CLAVIS_MCP_SECRET", ""))
            (cwd / "inside.txt").write_text("ok")
            try:
                (cwd.parent / "escape.txt").write_text("bad")
            except OSError:
                (cwd / "escape.txt").write_text("blocked")
            (cwd / "net.txt").write_text(
                str(socket.socket().connect_ex(("1.1.1.1", 80))))

            for line in sys.stdin:
                message = json.loads(line)
                method = message.get("method")
                if method == "initialize":
                    result = {"protocolVersion": "2025-03-26",
                              "capabilities": {"tools": {}},
                              "serverInfo": {"name": "sandbox", "version": "1"}}
                elif method == "tools/list":
                    result = {"tools": [{"name": "ping", "description": "Ping",
                                         "inputSchema": {"type": "object"}}]}
                else:
                    result = {}
                if "id" in message:
                    print(json.dumps({"jsonrpc": "2.0", "id": message["id"],
                                      "result": result}), flush=True)
        """), encoding="utf-8")
        config = {"sandbox": {"mode": "auto", "network": False}}
        self.runtime = McpRuntime(
            self.root, tool_error=lambda error: {"ok": False, "error": error},
            web_ua="clavis-test",
            sandbox=SandboxManager(config_provider=lambda: config))
        self.config = {"mcp": {"enabled": True, "servers": {"sandbox": {
            "command": sys.executable,
            "args": [str(self.script)],
            "cwd": str(self.work),
            "enabled": True,
        }}}}

    def tearDown(self):
        self.runtime.shutdown_all()
        self.temp.cleanup()

    def test_mcp_server_runs_inside_sandbox(self):
        old = os.environ.get("CLAVIS_MCP_SECRET")
        os.environ["CLAVIS_MCP_SECRET"] = "must-not-leak"
        try:
            state = self.runtime.refresh("sandbox", self.config)
        finally:
            if old is None:
                os.environ.pop("CLAVIS_MCP_SECRET", None)
            else:
                os.environ["CLAVIS_MCP_SECRET"] = old
        self.assertFalse(state["error"], state.get("error"))
        self.assertEqual([tool["name"] for tool in state["tools"]], ["ping"])
        self.assertEqual((self.work / "inside.txt").read_text(), "ok")
        self.assertEqual((self.work / "env.txt").read_text(), "")
        self.assertEqual((self.work / "escape.txt").read_text(), "blocked")
        self.assertFalse((self.root / "escape.txt").exists())
        self.assertNotEqual((self.work / "net.txt").read_text().strip(), "0")
