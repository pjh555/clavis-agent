from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from aif.cognitive.core import CognitiveCore
from aif.protocol import Intent, IntentKind
from aif.intent import build_context


class CognitiveCoreTests(unittest.TestCase):
    def test_followup_attaches_to_active_goal(self):
        with tempfile.TemporaryDirectory() as temp:
            core = CognitiveCore(Path(temp) / "aif.sqlite3")
            first = core.begin_turn("s", "打开王者荣耀并进入大厅")
            second = core.begin_turn("s", "继续")
            self.assertEqual(first.goal_id, second.goal_id)
            self.assertEqual(len(core.store.goals("s")), 1)

    def test_deictic_without_context_asks(self):
        with tempfile.TemporaryDirectory() as temp:
            core = CognitiveCore(Path(temp) / "aif.sqlite3")
            goal = core.begin_turn("s", "打开它")
            decision = core.decide(
                text="打开它",
                intent=Intent(kind=IntentKind.OPEN_APP, confidence=0.9,
                              utterance="打开它"),
                context=build_context("s", "d"), goal=goal)
            self.assertEqual(decision.action, "ask")
            self.assertIn("哪个应用", decision.clarification)

    def test_finish_records_lessons_and_goal_status(self):
        with tempfile.TemporaryDirectory() as temp:
            core = CognitiveCore(Path(temp) / "aif.sqlite3")
            goal = core.begin_turn("s", "打开设置")
            core.finish(session_id="s", goal=goal, status="succeeded",
                        reply="设置已打开")
            self.assertEqual(core.store.get_goal(goal.goal_id).status, "done")
            self.assertTrue(core.store.lessons("s"))

    def test_question_routes_to_respond(self):
        with tempfile.TemporaryDirectory() as temp:
            core = CognitiveCore(Path(temp) / "aif.sqlite3")
            goal = core.begin_turn("s", "这个应用是做什么的")
            decision = core.decide(
                text="这个应用是做什么的",
                intent=Intent(kind=IntentKind.CHAT, confidence=0.8,
                              utterance="这个应用是做什么的"),
                context=build_context("s", "d", active_app="Game"), goal=goal)
            self.assertEqual(decision.action, "respond")


if __name__ == "__main__":
    unittest.main()
