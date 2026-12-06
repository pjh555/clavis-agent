from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from aif.cognitive.utility_learning import UtilityLearner


class UtilityUCBTests(unittest.TestCase):
    def test_exploration_bonus_decays_with_updates(self):
        with tempfile.TemporaryDirectory() as temp:
            learner = UtilityLearner(Path(temp) / "aif.sqlite3")
            before = learner.ucb("ask", "action:high:balanced")
            for _ in range(10):
                learner.observe("ask", accepted=True, context="action:high:balanced")
            after = learner.ucb("ask", "action:high:balanced")
            self.assertGreater(before, after)


if __name__ == "__main__":
    unittest.main()
