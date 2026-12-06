from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from aif.capability_causal import CausalLearner
from aif.planning.models import NodeStatus, PlanNode


class CausalLearnerTests(unittest.TestCase):
    def test_failure_cause_and_success_effect(self):
        with tempfile.TemporaryDirectory() as temp:
            causal = CausalLearner(Path(temp) / "aif.sqlite3")
            failed = PlanNode("a", "a", capability="app_task")
            failed.status = NodeStatus.FAILED
            failed.error = "permission denied"
            causal.observe_node(failed, False)
            ok = PlanNode("b", "b", capability="app_task")
            ok.status = NodeStatus.DONE
            ok.result = {"foreground_after": ["app", "main"]}
            causal.observe_node(ok, True)
            claims = causal.claims("app_task")
            kinds = {(item.kind, item.name) for item in claims}
            self.assertIn(("precondition", "permission_granted"), kinds)
            self.assertIn(("effect", "foreground_changed"), kinds)


if __name__ == "__main__":
    unittest.main()
