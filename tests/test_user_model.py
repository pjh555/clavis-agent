from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from aif.user_model import UserModel


class UserModelTests(unittest.TestCase):
    def test_feedback_and_preferences(self):
        with tempfile.TemporaryDirectory() as temp:
            model = UserModel(Path(temp) / "aif.sqlite3")
            self.assertEqual(model.get("risk_tolerance"), "balanced")
            model.set("risk_tolerance", "strict")
            model.observe_feedback("proactive", True)
            model.observe_feedback("proactive", False)
            self.assertEqual(model.get("risk_tolerance"), "strict")
            self.assertAlmostEqual(model.acceptance_rate("proactive"), 0.5)
            self.assertEqual(model.snapshot()["preferences"]["risk_tolerance"],
                             "strict")


if __name__ == "__main__":
    unittest.main()
