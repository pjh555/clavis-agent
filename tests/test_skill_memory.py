from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from aif.control_flow import start_session
from aif.skill_memory import SkillStore


class SkillMemoryTests(unittest.TestCase):
    def test_multi_step_session_becomes_reusable_skill(self):
        with tempfile.TemporaryDirectory() as temp:
            store = SkillStore(Path(temp) / "aif.sqlite3")
            session = start_session("开始游戏", "game", "android", [
                {"id": "clear_blocker", "instruction": "关闭公告",
                 "action": "tap", "target": "取消", "coordinates": [1, 2]},
                {"id": "start", "instruction": "点击开始游戏",
                 "action": "tap", "target": "开始游戏",
                 "coordinates": [3, 4]},
            ])
            for step in session.steps:
                step.status = "done"
            session.status = "done"
            skill = store.learn(session)
            self.assertIsNotNone(skill)
            found = store.recall("开始游戏", "game")
            self.assertIsNotNone(found)
            plan = found.plan("开始游戏")
            self.assertEqual(len(plan.directives), 2)
            self.assertEqual(plan.directives[0].target, "取消")

    def test_single_step_is_not_a_skill(self):
        with tempfile.TemporaryDirectory() as temp:
            store = SkillStore(Path(temp) / "aif.sqlite3")
            session = start_session("关闭公告", "game", "android", [
                {"id": "close", "instruction": "关闭", "action": "tap",
                 "target": "取消"}])
            session.steps[0].status = "done"
            session.status = "done"
            self.assertIsNone(store.learn(session))


if __name__ == "__main__":
    unittest.main()
