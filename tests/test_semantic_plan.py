from __future__ import annotations

import unittest

from aif.planning.models import Budget, NodeKind, PlanNode, TaskPlan
from aif.planning.semantic import SemanticEnvironment, validate_semantics


class SemanticPlanTests(unittest.TestCase):
    def test_blocker_requires_dismiss_predecessor(self):
        plan = TaskPlan("p", "开始游戏", [
            PlanNode("start", "开始游戏", capability="app_task",
                     arguments={"goal": "开始游戏"})])
        result = validate_semantics(plan, SemanticEnvironment(blockers=("download",)))
        self.assertFalse(result.ok)
        self.assertEqual(result.errors[0].kind, "blocker")

    def test_side_effect_without_verify_is_warning(self):
        plan = TaskPlan("p", "tap", [
            PlanNode("tap", "tap", capability="android_tap",
                     arguments={"x": 1, "y": 2})])
        result = validate_semantics(plan)
        self.assertTrue(result.ok)
        self.assertEqual(result.warnings[0].kind, "verification")

    def test_resource_conflict_requires_dependency(self):
        plan = TaskPlan("p", "two taps", [
            PlanNode("a", "a", capability="android_tap", resources=("android",)),
            PlanNode("b", "b", capability="android_tap", resources=("android",))])
        result = validate_semantics(plan)
        self.assertFalse(result.ok)
        self.assertIn("resource", [item.kind for item in result.errors])

    def test_unknown_capability_is_error(self):
        plan = TaskPlan("p", "x", [PlanNode("a", "x", capability="missing")])
        result = validate_semantics(plan, SemanticEnvironment(
            capabilities=frozenset({"android_tap"})))
        self.assertFalse(result.ok)
        self.assertEqual(result.errors[0].kind, "capability")


if __name__ == "__main__":
    unittest.main()
