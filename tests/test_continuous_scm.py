from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from aif.capability_scm_continuous import ContinuousSCM


class ContinuousSCMTests(unittest.TestCase):
    def test_fit_predict_and_intervene(self):
        with tempfile.TemporaryDirectory() as temp:
            scm = ContinuousSCM(Path(temp) / "aif.sqlite3")
            scm.observe("app_task", {"app": 1.0}, {"app": 1.0,
                                                   "state": 1.0}, ok=True)
            scm.observe("app_task", {"app": 1.0}, {"app": 1.0,
                                                   "state": 1.0}, ok=True)
            scm.fit("app_task")
            prediction = scm.predict("app_task")
            self.assertGreater(prediction.effects["state"], 0.5)
            state = scm.intervene("app_task", {"app": 1.0})
            self.assertEqual(state["state"], 1.0)

    def test_counterfactual(self):
        with tempfile.TemporaryDirectory() as temp:
            scm = ContinuousSCM(Path(temp) / "aif.sqlite3")
            scm.observe("tap", {"target": 1.0}, {"target": 1.0,
                                                 "clicked": 1.0}, ok=True)
            scm.fit("tap")
            result = scm.counterfactual("tap", {"target": 1.0},
                                        {"clicked": 0.0})
            self.assertGreater(result["intervention"]["clicked"],
                               result["factual"]["clicked"])


if __name__ == "__main__":
    unittest.main()
