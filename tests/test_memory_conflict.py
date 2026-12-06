from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from aif.memory_facade import UnifiedMemory
from aif.planning import PlanNode, PlanRun, PlanStatus, TaskPlan


class MemoryConflictTests(unittest.TestCase):
    def test_preference_conflict_keeps_higher_weight(self):
        with tempfile.TemporaryDirectory() as temp:
            memory = UnifiedMemory(Path(temp) / "aif.sqlite3")
            memory.remember_preference("control", "close", "X", weight=5)
            result = memory.remember_preference("control", "close", "取消", weight=1)
            self.assertEqual(result["status"], "conflict")
            self.assertEqual(result["winner"], "X")
            self.assertTrue(memory.conflicts.recent())

    def test_goal_outcome_trains_gnn_and_features(self):
        with tempfile.TemporaryDirectory() as temp:
            memory = UnifiedMemory(Path(temp) / "aif.sqlite3")
            plan = TaskPlan("plan_mem", "打开设置", [
                PlanNode("a", "open settings", capability="open_app")])
            run = PlanRun(plan=plan, status=PlanStatus.SUCCEEDED,
                          started_at=0.0, finished_at=1.0)
            memory.plans.remember(plan, run)
            resolved = memory.resolve_goal("打开设置")
            self.assertTrue(resolved["ok"])
            memory.observe_goal_outcome("打开设置", resolved["winner"], True)
            self.assertGreater(memory.gnn_resolver.updates, 0)
            self.assertTrue(memory.semantic_learner.snapshot()[
                "feature_weights"])

    def test_goal_resolution_records_conflict(self):
        with tempfile.TemporaryDirectory() as temp:
            memory = UnifiedMemory(Path(temp) / "aif.sqlite3")
            result = memory.resolve_goal("打开设置")
            self.assertFalse(result["ok"])
            self.assertTrue(memory.conflicts.recent(1) == [])


if __name__ == "__main__":
    unittest.main()
