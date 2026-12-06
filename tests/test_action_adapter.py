from __future__ import annotations

import unittest

from aif.planning.action_adapter import (
    action_plan_to_task_plan, apply_action_status, sync_action_plan,
    task_plan_to_action_plan,
)
from aif.planning.models import NodeStatus
from aif.protocol import ActionPlan, ActionStep, RiskLevel, StepStatus


class ActionAdapterTests(unittest.TestCase):
    def test_round_trip_and_dependencies(self):
        plan = ActionPlan("p", "g", steps=[
            ActionStep("a", "first", "echo", {"x": 1},
                       risk=RiskLevel.LOW),
            ActionStep("b", "second", "echo", {"x": 2},
                       depends_on=["a"], risk=RiskLevel.HIGH),
        ])
        task_plan = action_plan_to_task_plan(
            plan, node_prefix="step", sequential=False)
        self.assertEqual([node.id for node in task_plan.nodes], ["a", "b"])
        self.assertEqual(task_plan.nodes[1].depends_on, ("a",))
        task_plan.nodes[0].status = NodeStatus.DONE
        task_plan.nodes[0].result = {"ok": True}
        sync_action_plan(plan, task_plan)
        self.assertEqual(plan.steps[0].status, StepStatus.SUCCEEDED)
        self.assertEqual(plan.steps[0].result, {"ok": True})
        back = task_plan_to_action_plan(task_plan)
        self.assertEqual([step.step_id for step in back.steps], ["a", "b"])

    def test_apply_action_status(self):
        action = ActionPlan("p", "g", steps=[
            ActionStep("a", "first", "echo", status=StepStatus.FAILED,
                       error="boom")])
        task = action_plan_to_task_plan(
            action, node_prefix="step", sequential=False)
        apply_action_status(task, action)
        self.assertEqual(task.nodes[0].status, NodeStatus.FAILED)
        self.assertEqual(task.nodes[0].error, "boom")


if __name__ == "__main__":
    unittest.main()
