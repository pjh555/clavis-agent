from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from aif.planning import (
    Evidence, PlanNode, PlanRecorder, PlanScenario, PlanStatus, TaskPlan,
    compare, evaluate, summarize,
)
from aif.planning.runtime import NodeResult


class EvaluationTests(unittest.TestCase):
    def scenario(self, forbidden=(), required=0, max_steps=10):
        plan = TaskPlan("p", "goal", [
            PlanNode("a", "a", capability="echo"),
            PlanNode("b", "b", capability="echo", depends_on=("a",)),
        ])
        return PlanScenario("s", plan, forbidden_tools=forbidden,
                            required_evidence=required, max_steps=max_steps)

    def test_success_and_metrics(self):
        def execute(node, context):
            return NodeResult(True, evidence=[Evidence("text", "test", node.id)])

        result = evaluate(self.scenario(required=1), execute)
        self.assertTrue(result.ok, result.error)
        self.assertEqual(result.steps, 2)
        self.assertEqual(result.tool_calls, 2)
        self.assertEqual(result.evidence, 2)
        metrics = summarize([result])
        self.assertEqual(metrics["success_rate"], 1.0)

    def test_forbidden_tool_fails_scenario(self):
        result = evaluate(
            self.scenario(forbidden=("echo",)),
            lambda node, context: NodeResult(True))
        self.assertFalse(result.ok)
        self.assertEqual(result.forbidden_calls, ("echo", "echo"))
        self.assertIn("forbidden", result.error)

    def test_step_budget_fails_scenario(self):
        result = evaluate(self.scenario(max_steps=1),
                          lambda node, context: NodeResult(True))
        self.assertFalse(result.ok)
        self.assertIn("steps", result.error)

    def test_baseline_gate(self):
        result = evaluate(self.scenario(), lambda node, context: NodeResult(True))
        baseline = {"scenarios": {"s": {"ok": True, "steps": 1, "latency_ms": 1}}}
        errors = compare([result], baseline)
        self.assertTrue(any("step budget" in item for item in errors))
        self.assertEqual(compare([result], {"scenarios": {"s": {
            "ok": True, "steps": result.steps, "latency_ms": result.latency_ms}}}), [])

    def test_recorder_round_trip(self):
        with tempfile.TemporaryDirectory() as temp:
            recorder = PlanRecorder(Path(temp) / "results.jsonl")
            result = evaluate(self.scenario(), lambda node, context: NodeResult(True))
            recorder.record(result)
            loaded = recorder.read()
            self.assertEqual(loaded[0]["id"], "s")
            self.assertTrue(loaded[0]["ok"])

    def test_success_status_with_wrong_answer_fails_and_scenario_is_repeatable(self):
        plan = TaskPlan("p", "compute answer", [PlanNode("answer", "answer", capability="echo")])
        scenario = PlanScenario("answer", plan, expected_outputs={
            "answer": {"answer": 42, "evidence.ids": ["source"]}})
        wrong = evaluate(scenario, lambda *_: NodeResult(
            True, output={"answer": 41, "evidence": {"ids": ["invented"]}}))
        self.assertEqual(wrong.status, "succeeded")
        self.assertFalse(wrong.ok)
        self.assertEqual(len(wrong.failed_checks), 2)
        right = evaluate(scenario, lambda *_: NodeResult(
            True, output={"answer": 42, "evidence": {"ids": ["source"]}}))
        self.assertTrue(right.ok, right.error)
        self.assertEqual(right.steps, 1)

    def test_baseline_needs_all_registered_scenarios(self):
        self.assertEqual(compare([], {"scenarios": {"answer": {"ok": True}}}),
                         ["answer: scenario was not evaluated"])


if __name__ == "__main__":
    unittest.main()
