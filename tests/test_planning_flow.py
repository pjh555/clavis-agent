from __future__ import annotations

import unittest

from aif.planning.executor import PlanNodeExecutor
from aif.planning.flow import FlowContext
from aif.planning.models import NodeKind, PlanNode, TaskPlan
from aif.planning.runtime import NodeResult, PlanRuntime


def body(name="echo"):
    return [PlanNode(name, name, capability="echo",
                     arguments={"value": name}).as_dict()]


class PlanningFlowTests(unittest.TestCase):
    def test_branch_runs_selected_body(self):
        called = []

        def act(node, context):
            called.append(node.capability)
            return NodeResult(True, output=node.arguments)

        plan = TaskPlan("p", "branch", [
            PlanNode("choose", "choose", kind=NodeKind.BRANCH,
                     metadata={"condition": {"kind": "text", "expected": "yes"},
                               "then": body("then"), "else": body("else")})])
        executor = PlanNodeExecutor(act, flow_context=FlowContext(text="yes"))
        run = PlanRuntime(max_workers=1).run(plan, executor)
        self.assertEqual(run.status.value, "succeeded")
        self.assertEqual(called, ["echo"])

    def test_loop_runs_body_until_condition(self):
        calls = []

        def act(node, context):
            calls.append(node.goal)
            return NodeResult(True, output={})

        plan = TaskPlan("p", "loop", [
            PlanNode("repeat", "repeat", kind=NodeKind.LOOP,
                     metadata={"body": body("step"), "max_iterations": 3,
                               "until": {"kind": "field", "name": "stop",
                                         "expected": "yes"}})])
        executor = PlanNodeExecutor(
            act, flow_context=FlowContext(fields={"stop": "yes"}))
        run = PlanRuntime(max_workers=1).run(plan, executor)
        self.assertEqual(run.status.value, "succeeded")
        self.assertEqual(calls, ["step"])

    def test_loop_is_bounded_without_stop(self):
        calls = []

        def act(node, context):
            calls.append(node.goal)
            return NodeResult(True, output={})

        plan = TaskPlan("p", "loop", [
            PlanNode("repeat", "repeat", kind=NodeKind.LOOP,
                     metadata={"body": body("step"), "max_iterations": 3,
                               "until": {"kind": "always", "expected": False}})])
        # An always-true condition would stop immediately; use a missing field
        # to force the bounded loop.
        plan.nodes[0].metadata["until"] = {"kind": "field", "name": "never",
                                           "expected": "yes"}
        run = PlanRuntime(max_workers=1).run(
            plan, PlanNodeExecutor(act, flow_context=FlowContext()))
        self.assertEqual(run.status.value, "succeeded")
        self.assertEqual(calls, ["step", "step", "step"])


if __name__ == "__main__":
    unittest.main()
