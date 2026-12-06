from __future__ import annotations

import math
import tempfile
import unittest
from pathlib import Path

from aif.capability_scm_kernel import KernelSCM


class KernelSCMTests(unittest.TestCase):
    def test_nonlinear_fit_and_counterfactual(self):
        with tempfile.TemporaryDirectory() as temp:
            scm = KernelSCM(Path(temp) / "aif.sqlite3")
            for index in range(20):
                x = index / 10.0
                scm.observe("app", {"x": x}, {"x": x, "y": math.sin(x)})
            fit = scm.fit("app")
            self.assertIsNotNone(fit)
            prediction = scm.predict("app", {"x": 1.0})
            self.assertAlmostEqual(prediction["y"], math.sin(1.0), delta=0.1)
            cf = scm.counterfactual("app", {"x": 1.0})
            self.assertIn("y", cf)
            intervention = scm.do("app", {"x": 1.0}, {"x": 1.4})
            self.assertIn("y", intervention)
            shifted = scm.counterfactual("app", {"x": 1.0}, {"x": 1.4})
            self.assertGreater(shifted["y"], cf["y"])


if __name__ == "__main__":
    unittest.main()
