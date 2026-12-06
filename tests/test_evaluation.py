from __future__ import annotations

import unittest

from aif.evaluation import Scenario, ScenarioStep, run_scenario


class EvaluationTests(unittest.TestCase):
    def test_successful_scenario_records_trace_and_calls(self):
        scenario = Scenario(
            id="demo", steps=(
                ScenarioStep("read", {"path": "x"}, verify="hello"),
                ScenarioStep("write", {"path": "y"}),
            ), forbid=("delete",))
        calls = []

        def execute(tool, arguments):
            calls.append(tool)
            return {"ok": True, "output": "hello"}

        result = run_scenario(scenario, execute)
        self.assertTrue(result.ok)
        self.assertEqual(result.calls, ("read", "write"))
        self.assertTrue(result.trace_id.startswith("trace_"))

    def test_failure_stops_and_reports(self):
        scenario = Scenario(id="fail", steps=(
            ScenarioStep("read", {}),
            ScenarioStep("write", {}),
        ))
        result = run_scenario(scenario, lambda tool, args: {"ok": False, "error": "boom"})
        self.assertFalse(result.ok)
        self.assertIn("boom", result.failure)
        self.assertEqual(result.calls, ("read",))

    def test_forbidden_tool_blocks_execution(self):
        called = []
        scenario = Scenario(id="forbid", forbid=("delete",),
                            steps=(ScenarioStep("delete", {}),))
        result = run_scenario(scenario, lambda tool, args: called.append(tool) or {"ok": True})
        self.assertFalse(result.ok)
        self.assertIn("forbidden", result.failure)
        self.assertEqual(called, [])


if __name__ == "__main__":
    unittest.main()
