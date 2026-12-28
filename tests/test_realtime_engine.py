"""Exercise the AIF planner, streaming, approval and nested cancellation boundaries."""
from __future__ import annotations

import threading
import unittest
from unittest.mock import Mock

import test_engine

from aif.cognitive.base import ModelReply, ToolCall
from aif.cognitive.engine import TurnRequest
from aif.protocol import Modality
from aif.realtime.brain import AgentBrain, Turn
from aif.terminal.execution_composition import turn_payload


class LiveTurnTests(unittest.TestCase):
    def setUp(self):
        self.host = test_engine.EngineTests()
        self.host.setUp()
        self.addCleanup(self.host.tearDown)
        self.config = {"realtime": {"enabled": True}, "computer_control": {
            "enabled": True, "allow_shell": True, "allow_audio": True}}
        self.views = []
        self.events = []

    def run_agent(self, engine, text, *, voice=False, cancellation=None):
        def chat(config, message, session, **kwargs):
            return turn_payload(engine.handle_turn(
                TurnRequest(message=message, session_id=session, **kwargs)))

        brain = AgentBrain(chat, lambda: self.config)
        turn = Turn("t", "only-session", text, voice, cancellation or threading.Event())

        def view():
            self.views.append(len(self.views))
            return {"controls": [{"name": f"desktop-sample-{len(self.views)}"}]}
        return brain(turn, self.events.append, view)

    def test_watch_context_is_live_and_never_accumulates_in_history(self):
        provider = test_engine.FakeProvider()
        engine, calls = self.host.make_engine(self.config, provider)
        result = self.run_agent(engine, "查看控件树")
        self.assertEqual(result["text"], "done")
        self.assertEqual(len(calls), 1)
        self.assertEqual(len(provider.requests), 2)
        for i, request in enumerate(provider.requests):
            self.assertIn(f"desktop-sample-{i + 1}", str(request.messages))
            self.assertEqual(str(request.messages).count("desktop-sample-"), 1)
        self.assertNotIn("desktop-sample-", str(self.host.history))
        self.assertIn("tool_start", [event["type"] for event in self.events])

    def test_model_reply_after_stop_cannot_issue_an_action(self):
        cancellation = threading.Event()
        class Delayed(test_engine.FakeProvider):
            def stream(self, request):
                yield {"type": "delta", "text": "waiting"}
                cancellation.set()
                yield {"type": "done", "reply": ModelReply(
                    tool_calls=[ToolCall(id="c", name="set_audio_volume", arguments={"percent": 40})])}

            def complete(self, request):
                raise AssertionError("Never retry when the user interrupted")

        engine, calls = self.host.make_engine(self.config, Delayed())
        result = self.run_agent(engine, "调整一下音量", cancellation=cancellation)
        self.assertEqual(calls, [])
        self.assertEqual(result["status"], "cancelled")
        self.assertFalse(self.host.history.get("only-session"))
        self.assertNotIn("tool_start", [event["type"] for event in self.events])

    def test_approval_is_not_accepted_from_background_audio(self):
        provider = test_engine.FakeProvider("run_shell", {"command": "true"})
        engine, calls = self.host.make_engine(self.config, provider)
        result = self.run_agent(engine, "执行需要确认的操作")
        self.assertEqual(result["status"], "waiting_confirmation")
        self.assertEqual(calls, [])
        reply = self.run_agent(engine, "确认", voice=True)
        self.assertIn("文字确认", reply["text"])
        self.assertEqual(calls, [])
        resumed = self.run_agent(engine, "确认")
        self.assertEqual(len(calls), 1, resumed)
        self.assertEqual(resumed["status"], "succeeded", resumed)

    def test_disabled_service_rejects_input_before_chat(self):
        chat = Mock()
        turn = Turn("t", "s", "hello", False)
        with self.assertRaises(RuntimeError):
            AgentBrain(chat, lambda: {})(turn, self.events.append, lambda: {})
        chat.assert_not_called()
