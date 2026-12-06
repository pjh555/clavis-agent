from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from aif.control import ControlDirective, ControlPlan
from aif.control_memory import ControlMemory


class ControlMemoryTests(unittest.TestCase):
    def test_remember_recall_roundtrip(self):
        with tempfile.TemporaryDirectory() as temp:
            memory = ControlMemory(Path(temp) / "aif.sqlite3")
            plan = ControlPlan("关闭公告", "game", "execute", (
                ControlDirective("close", "点击 X", "tap", "X",
                                 {"x": 10, "y": 20}, {"dialog_closed": True},
                                 0.9, (10, 20)),))
            memory.remember(app="game", goal="关闭公告", width=100, height=200,
                            plan=plan)
            found = memory.recall(app="game", goal="关闭公告", width=100, height=200)
            self.assertIsNotNone(found)
            self.assertEqual(found.directives[0].coordinates, (10, 20))
            self.assertIsNone(memory.recall(app="game", goal="关闭公告",
                                            width=101, height=200))

    def test_cross_resolution_recall_scales_coordinates(self):
        from aif.control import ControlDirective, ControlPlan
        with tempfile.TemporaryDirectory() as temp:
            memory = ControlMemory(Path(temp) / "aif.sqlite3")
            plan = ControlPlan("关闭更新公告", "game", "execute", (
                ControlDirective("close", "点击 X", "tap", "X", {}, {}, 0.9, (10, 20)),))
            memory.remember(app="game", goal="关闭更新公告", width=100, height=200, plan=plan)
            found = memory.recall_any(goal="关闭公告", width=200, height=400)
            self.assertIsNotNone(found)
            self.assertEqual(found.directives[0].coordinates, (20, 40))

    def test_similar_goal_recall_across_app(self):
        from aif.control import ControlDirective, ControlPlan
        with tempfile.TemporaryDirectory() as temp:
            memory = ControlMemory(Path(temp) / "aif.sqlite3")
            plan = ControlPlan("关闭更新公告", "game", "execute", (
                ControlDirective("close", "点击 X", "tap", "X", {}, {}, 0.9, (10, 20)),))
            memory.remember(app="game", goal="关闭更新公告", width=100, height=200, plan=plan)
            found = memory.recall_similar(goal="关闭公告", width=100, height=200)
            self.assertIsNotNone(found)
            self.assertEqual(found.directives[0].target, "X")


if __name__ == "__main__":
    unittest.main()
