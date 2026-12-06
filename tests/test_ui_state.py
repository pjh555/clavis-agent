from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from aif.grounding import GroundedElement
from aif.ui_state import UiStateStore, UiStateTracker


def element(text):
    return GroundedElement("e" + text, "button", text, (0, 0, 10, 10),
                           (5, 5), 0.9, "ocr", True)


class UiStateTests(unittest.TestCase):
    def test_transition_and_visit_history_persist(self):
        with tempfile.TemporaryDirectory() as temp:
            store = UiStateStore(Path(temp) / "aif.sqlite3")
            tracker = UiStateTracker(store=store)
            first = tracker.observe(app="game", activity=".Main",
                                    text="大厅", elements=(element("开始游戏"),))
            second = tracker.observe(app="game", activity=".Main",
                                     text="公告 取消", elements=(element("取消"),))
            third = tracker.observe(app="game", activity=".Main",
                                    text="大厅", elements=(element("开始游戏"),))
            self.assertNotEqual(first.page_key, second.page_key)
            self.assertEqual(third.page_key, first.page_key)
            self.assertEqual(third.visits, 2)
            transitions = store.transitions(first.page_key)
            self.assertTrue(any(item["to_page"] == second.page_key
                                for item in transitions))
            self.assertEqual(len(tracker.history), 3)

    def test_element_hierarchy_is_stored(self):
        container = GroundedElement("panel", "panel", "面板", (0, 0, 300, 200),
                                    (150, 100), 0.9, "uia", True)
        button = GroundedElement("save", "button", "保存", (20, 20, 80, 40),
                                 (60, 40), 0.9, "uia", True)
        tracker = UiStateTracker()
        state = tracker.observe(app="app", activity=".A", text="面板 保存",
                                elements=(container, button))
        self.assertEqual(state.graph["children"][container.stable_key],
                         [button.stable_key])
        self.assertIn(container.stable_key, state.graph["roots"])

    def test_same_screen_does_not_add_history(self):
        tracker = UiStateTracker()
        first = tracker.observe(app="app", activity=".A", text="hello")
        second = tracker.observe(app="app", activity=".A", text="hello")
        self.assertEqual(first.page_key, second.page_key)
        self.assertEqual(len(tracker.history), 1)


if __name__ == "__main__":
    unittest.main()
