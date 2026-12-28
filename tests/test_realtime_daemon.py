"""Exercise daemon composition, AIF, SSE model streaming and WebSocket on loopback."""
from __future__ import annotations

import importlib.util
import json
import os
import queue
import tempfile
import threading
import unittest
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from aif.realtime.client import open_connection

_DAEMON = Path(__file__).resolve().parents[1] / "clavis-agentd.py"


class LocalModel(BaseHTTPRequestHandler):
    """OpenAI-compatible SSE fixture. Hold the first reply open across commands."""

    def log_message(self, *args):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.calls.put((self.path, body))
        if self.path != "/v1/chat/completions" or body.get("stream") is not True:
            self.send_error(400)
            return
        first = "第一轮" in json.dumps(body["messages"][-1], ensure_ascii=False)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()

        def delta(text):
            event = {"choices": [{"delta": {"content": text}}]}
            self.wfile.write(("data: " + json.dumps(event) + "\n\n").encode())
            self.wfile.flush()

        try:
            if first:
                delta("片段")
                self.server.release.wait(timeout=10)
                delta("结尾")
            else:
                delta("新")
                delta("回复")
            self.wfile.write(b"data: [DONE]\n\n")
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            if first:
                self.server.finished.set()


class DaemonDuplexTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        cfg = root / "agent.json"
        self.enterContext(patch.dict(os.environ, HOME=str(root), CLAVIS_AGENT_CONFIG=str(cfg),
                                     CLAVIS_AGENT_STATE=str(root / "state"), PATH=""))
        model = self.model = ThreadingHTTPServer(("127.0.0.1", 0), LocalModel)
        model.calls = queue.Queue()
        model.release, model.finished = threading.Event(), threading.Event()
        listener = threading.Thread(target=model.serve_forever, args=(0.05,), daemon=True)
        listener.start()
        self.addCleanup(model.server_close)
        self.addCleanup(listener.join, 2)
        self.addCleanup(model.shutdown)
        base_url = f"http://127.0.0.1:{model.server_port}/v1"
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

        def only_local(request, **options):
            if request.full_url != base_url + "/chat/completions":
                raise AssertionError("Unexpected provider destination")
            return opener.open(request, **options)

        self.enterContext(patch("urllib.request.urlopen", only_local))
        cfg.write_text(json.dumps({
            "provider": "OpenAI", "api_style": "chat", "base_url": base_url,
            "model": "fixture", "timeout": 6, "mcp": {"enabled": False},
            "computer_control": {"enabled": True, "allow_android": False, "working_dir": str(root)},
            "aif": {"rl": {"enabled": False}},
            "realtime": {"enabled": True, "port": 0},
        }), encoding="utf-8")
        loader = importlib.util.spec_from_file_location("_realtime_daemon", _DAEMON)
        agent = self.agent = importlib.util.module_from_spec(loader)
        loader.loader.exec_module(agent)
        self.addCleanup(agent._AGENT_RUNTIME.close)
        self.addCleanup(agent._stop_daemon_workers)
        # Only desktop discovery is replaced. Use the actual runtime and provider.
        agent._environment_snapshot = lambda cfg: {}
        agent._niri_windows = lambda cfg: [{"id": 9, "title": "FixtureWindow", "is_focused": True}]
        agent._API_AUTH.token()
        self.server = agent._build_realtime_server(agent.load_config()).start()
        self.addCleanup(self.drain)
        self.ws = open_connection(self.server.port, agent._API_AUTH.path)
        self.addCleanup(self.ws.close)
        self.addCleanup(model.release.set)
        self.ready = self.receive("session.ready")

    def drain(self):
        self.assertTrue(self.server.close())

    def send(self, kind, **fields):
        self.ws.send(json.dumps({"type": kind, **fields}))

    def receive(self, kind):
        event = json.loads(self.ws.recv(timeout=5))
        self.assertEqual(event["type"], kind, event)
        return event

    def begin(self):
        self.send("text", text="请用中文回复第一轮")
        turn = self.receive("turn.started")["turn_id"]
        first = self.receive("response.delta")
        self.assertEqual(first["turn_id"], turn)
        self.assertEqual(first["text"], "片段")
        self.assertFalse(self.model.finished.is_set())
        path, body = self.model.calls.get(timeout=1)
        self.assertEqual(path, "/v1/chat/completions")
        self.assertTrue(body["stream"])
        self.assertEqual(body["model"], "fixture")
        return turn, body

    def test_context_and_text_reach_aif_stream_before_http_finishes(self):
        self.send("watch")
        observed = {json.loads(self.ws.recv(timeout=3))["type"] for _ in range(2)}
        self.assertEqual(observed, {"watch.started", "desktop.window"})
        turn, body = self.begin()
        self.assertIn("FixtureWindow", json.dumps(body["messages"]))
        self.send("ping")
        self.receive("pong")
        self.model.release.set()
        self.assertEqual(self.receive("response.delta")["text"], "结尾")
        result = self.receive("response.done")
        self.assertEqual(result["text"], "片段结尾")
        self.assertEqual(result["turn_id"], turn)
        self.assertTrue(result["task_id"])
        self.assertEqual(result["status"], "succeeded")
        self.assertEqual(self.receive("turn.done")["turn_id"], turn)

    def test_stop_then_replace_blocked_aif_stream(self):
        previous, _ = self.begin()
        self.send("stop")
        self.assertEqual(self.receive("turn.cancelled")["turn_id"], previous)
        self.receive("stopped")
        self.send("text", text="请用中文回复第二轮")
        current = self.receive("turn.started")["turn_id"]
        self.assertNotEqual(previous, current)
        self.assertEqual(self.receive("response.delta")["text"], "新")
        self.assertEqual(self.receive("response.delta")["text"], "回复")
        self.assertEqual(self.receive("response.done")["text"], "新回复")
        self.assertEqual(self.receive("turn.done")["turn_id"], current)
        # Finish the obsolete HTTP stream only after the replacement turn has
        # committed. Neither the socket nor durable history may replay it.
        self.assertFalse(self.model.finished.is_set())
        self.model.release.set()
        self.assertTrue(self.model.finished.wait(2))
        self.send("ping")
        self.receive("pong")
        self.ws.close()
        self.assertTrue(self.server.close())
        history = self.agent.load_history(self.ready["session_id"])
        self.assertEqual([(item["role"], item["content"]) for item in history],
                         [("user", "请用中文回复第二轮"), ("assistant", "新回复")])
