from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from aif.execution_state import ExecutionState
from aif.planning import PlanNode, PlanRun, PlanStatus, TaskPlan


class ExecutionStateTests(unittest.TestCase):
    def test_append_and_query_run_snapshot(self):
        with tempfile.TemporaryDirectory() as temp:
            state = ExecutionState(Path(temp) / "aif.sqlite3")
            plan = TaskPlan("p1", "goal", [
                PlanNode("n1", "step", capability="echo")], task_id="t1")
            run = PlanRun(plan=plan, status=PlanStatus.SUCCEEDED,
                          started_at=1.0, finished_at=2.0,
                          metrics={"nodes": 1})
            run_id = state.record(run)
            self.assertIn("p1", run_id)
            record = state.get(run_id)
            self.assertEqual(record["task_id"], "t1")
            self.assertEqual(record["status"], "succeeded")
            self.assertEqual(len(state.recent(task_id="t1")), 1)
            self.assertEqual(state.recent(task_id="other"), [])


if __name__ == "__main__":
    unittest.main()
