from __future__ import annotations

import unittest

from aif.capability_semantics import CapabilityRegistrySemantics
from aif.planning.models import NodeKind, PlanNode, TaskPlan
from aif.planning.simulator import simulate_plan


class PlanSimulatorTests(unittest.TestCase):
    def test_effects_and_preconditions(self):
        semantics = CapabilityRegistrySemantics.from_names(["app_task"])
        plan = TaskPlan("p", "open", [PlanNode("a", "open", capability="app_task")])
        result = simulate_plan(plan, semantics=semantics, app="game", strict=True)
        self.assertTrue(result.ok)
        self.assertIn("app_state_changed", result.final_state.facts)

    def test_missing_precondition_is_error_in_strict_mode(self):
        semantics = CapabilityRegistrySemantics.from_names(["app_task"])
        plan = TaskPlan("p", "open", [PlanNode("a", "open", capability="app_task")])
        result = simulate_plan(plan, semantics=semantics, strict=True)
        self.assertFalse(result.ok)
        self.assertTrue(any(item.kind == "precondition" for item in result.issues))

    def test_branch_body_is_simulated(self):
        semantics = CapabilityRegistrySemantics.from_names(["app_task"])
        plan = TaskPlan("p", "branch", [
            PlanNode("choose", "choose", kind=NodeKind.BRANCH,
                     metadata={"condition": {"kind": "text", "expected": "yes"},
                               "then": [PlanNode("a", "a", capability="app_task").as_dict()],
                               "else": []})])
        result = simulate_plan(plan, semantics=semantics, app="game",
                               text="yes", strict=True)
        self.assertTrue(result.ok)
        self.assertIn("app_state_changed", result.final_state.facts)

    def test_loop_body_effects_are_simulated(self):
        semantics = CapabilityRegistrySemantics.from_names(["app_task"])
        plan = TaskPlan("p", "loop", [
            PlanNode("repeat", "repeat", kind=NodeKind.LOOP,
                     metadata={"body": [PlanNode("a", "a",
                                                 capability="app_task").as_dict()],
                               "max_iterations": 2,
                               "until": {"kind": "always"}})])
        result = simulate_plan(plan, semantics=semantics, app="game",
                               strict=True)
        self.assertTrue(result.ok)
        self.assertIn("app_state_changed", result.final_state.facts)

    def test_resource_conflict(self):
        semantics = CapabilityRegistrySemantics.from_names(["app_task", "android_tap"])
        plan = TaskPlan("p", "x", [
            PlanNode("a", "a", capability="app_task", resources=("android",)),
            PlanNode("b", "b", capability="android_tap", resources=("android",)),
        ])
        result = simulate_plan(plan, semantics=semantics, app="game")
        self.assertFalse(result.ok)
        self.assertTrue(any(item.kind == "resource_conflict" for item in result.issues))


if __name__ == "__main__":
    unittest.main()
