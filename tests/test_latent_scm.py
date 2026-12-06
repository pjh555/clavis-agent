from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from aif.capability_scm_latent import LatentSCM


class LatentSCMTests(unittest.TestCase):
    def test_fit_abduct_and_counterfactual(self):
        with tempfile.TemporaryDirectory() as temp:
            scm = LatentSCM(Path(temp) / "aif.sqlite3")
            for index in range(12):
                u = 0.5 if index % 2 else -0.5
                before = {"app": 1.0 + 0.1 * u, "target": 1.0 + 0.2 * u}
                after = {"app": before["app"], "target": before["target"],
                         "state": 1.0 + 0.8 * u}
                scm.observe("app_task", before, after)
            fit = scm.fit("app_task")
            self.assertIsNotNone(fit)
            latent = scm.abduct("app_task", {"app": 1.1, "target": 1.2})
            counterfactual = scm.counterfactual(
                "app_task", {"app": 1.1, "target": 1.2})
            self.assertIn("state", counterfactual)
            self.assertIsInstance(latent, float)


if __name__ == "__main__":
    unittest.main()
