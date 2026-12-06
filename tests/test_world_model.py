from __future__ import annotations

import unittest

from aif.planning.models import PlanNode, TaskPlan
from aif.world_model import WorldModel


class _Learner:
    def stats(self, name):
        return {"success_rate": 0.8 if name == "good" else 0.2,
                "samples": 10}
    def snapshot(self, limit=50):
        return [{"name": "good", "samples": 10}]
    def scm_summary(self, name):
        return {"name": name, "kernel": {"features": []}}
    class discovery:
        @staticmethod
        def discover(*args, **kwargs):
            return type("D", (), {"as_dict": lambda self: {
                "samples": 2, "variables": ["x"], "edges": []}})()
class _Value:
    def predict(self, plan):
        return 0.6
    def snapshot(self):
        return {"updates": 1}


class WorldModelTests(unittest.TestCase):
    def test_plan_prior_and_snapshot(self):
        model = WorldModel(_Learner(), value_model=_Value())
        plan = TaskPlan("p", "g", [
            PlanNode("a", "a", capability="good"),
            PlanNode("b", "b", capability="bad")])
        prior = model.plan_prior(plan)
        self.assertGreater(prior, 0.3)
        snapshot = model.snapshot()
        self.assertEqual(snapshot["value_model"]["updates"], 1)
        self.assertEqual(snapshot["causal"]["samples"], 2)


if __name__ == "__main__":
    unittest.main()
