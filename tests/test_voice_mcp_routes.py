from __future__ import annotations

import unittest

from aif.terminal.http_router import HttpRouter
from aif.terminal.mcp_routes import McpRouteDependencies, register_mcp_routes
from aif.terminal.voice_routes import VoiceRouteDependencies, register_voice_routes


def voice_deps():
    return VoiceRouteDependencies(
        voice_state=lambda: {"state": "idle"},
        voice_capabilities=lambda: {"stt": True},
        wake_state=lambda: {"active": True},
        listen=lambda: {"ok": True, "text": "hi"},
        stop=lambda: {"ok": True},
        tts=lambda text: {"ok": True, "path": "/tmp/a.wav", "text": text},
        speak=lambda text, verify: {"ok": True, "text": text, "verify": verify},
        phrase=lambda app, actions, context: {"phrase": "开始吧", "grounding": {}},
        wake_start=lambda: {"ok": True},
        wake_stop=lambda: {"ok": True},
        wake_ack=lambda: {"ok": True, "state": {}})


class VoiceRouteTests(unittest.TestCase):
    def setUp(self):
        self.router = HttpRouter()
        register_voice_routes(self.router, voice_deps())

    def test_voice_state_contract(self):
        response = self.router.dispatch("GET", "/v1/voice/state", {}, lambda: {})
        self.assertTrue(response.body["ok"])
        self.assertEqual(response.body["capabilities"]["stt"], True)

    def test_tts_passes_text(self):
        response = self.router.dispatch("POST", "/v1/voice/tts", {},
                                        lambda: {"text": "你好"})
        self.assertEqual(response.body["text"], "你好")

    def test_speak_route_passes_verification_flag(self):
        response = self.router.dispatch("POST", "/v1/voice/speak", {},
                                        lambda: {"text": "你好", "verify": True})
        self.assertTrue(response.body["verify"])

    def test_phrase_route(self):
        response = self.router.dispatch("POST", "/v1/voice/phrase", {},
                                        lambda: {"app": "游戏", "actions": ["开局"]})
        self.assertEqual(response.body["phrase"], "开始吧")


class McpRouteTests(unittest.TestCase):
    def setUp(self):
        self.router = HttpRouter()
        register_mcp_routes(self.router, McpRouteDependencies(
            status=lambda: [{"name": "time"}],
            tools=lambda: [{"full": "mcp__time__now", "server": "time"}],
            call=lambda name, args: {"ok": True, "name": name, "args": args},
            set_server=lambda name, cfg: (True, "")))

    def test_mcp_call_validation(self):
        bad = self.router.dispatch("POST", "/v1/mcp/call", {}, lambda: {})
        self.assertEqual(bad.status, 400)
        good = self.router.dispatch("POST", "/v1/mcp/call", {},
                                    lambda: {"name": "mcp__time__now", "arguments": {"a": 1}})
        self.assertEqual(good.body["name"], "mcp__time__now")

    def test_mcp_tools_contract(self):
        response = self.router.dispatch("GET", "/v1/mcp/tools", {}, lambda: {})
        self.assertEqual(len(response.body["tools"]), 1)


if __name__ == "__main__":
    unittest.main()
