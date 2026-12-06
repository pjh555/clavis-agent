from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from aif.capability_scm import StructuralCausalModel


class SCMTests(unittest.TestCase):
    def test_intervention_and_counterfactual(self):
        with tempfile.TemporaryDirectory() as temp:
            scm = StructuralCausalModel(Path(temp) / "aif.sqlite3")
            scm.observe("app_task", {"app_available"}, {"app_state_changed"},
                        ok=True)
            intervention = scm.intervene("app_task", {"app_available"})
            self.assertIn("app_state_changed", intervention.effects)
            cf = scm.counterfactual("app_task", "app_state_changed",
                                    {"app_available"})
            self.assertTrue(cf["would_hold_under_intervention"])

    def test_missing_precondition_edge(self):
        with tempfile.TemporaryDirectory() as temp:
            scm = StructuralCausalModel(Path(temp) / "aif.sqlite3")
            scm.observe("app_task", set(), set(), ok=False,
                        missing={"permission_granted"})
            edges = scm.edges("permission_granted")
            self.assertTrue(any(edge.effect == "app_task:success" for edge in edges))


if __name__ == "__main__":
    unittest.main()
