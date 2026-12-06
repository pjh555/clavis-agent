from __future__ import annotations

import unittest

from aif.control_flow import start_session
from aif.control_undo import build_compensation


class ControlUndoTests(unittest.TestCase):
    def test_tap_and_text_have_compensation(self):
        session = start_session("x", "app", "android", [
            {"id": "tap", "action": "tap", "target": "确定"},
            {"id": "type", "action": "type", "target": "",
             "arguments": {"text": "hello"}},
        ])
        for step in session.steps:
            step.status = "done"
        actions = build_compensation(session)
        self.assertEqual(actions[0].kind, "delete_text")
        self.assertEqual(actions[0].arguments["count"], 5)
        self.assertEqual(actions[1].kind, "back")

    def test_irreversible_action_is_marked(self):
        session = start_session("x", "app", "android", [
            {"id": "buy", "action": "tap", "target": "购买"},
        ])
        session.steps[0].status = "done"
        actions = build_compensation(session)
        self.assertEqual(actions[0].kind, "manual")
        self.assertFalse(actions[0].reversible)


if __name__ == "__main__":
    unittest.main()
