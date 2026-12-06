from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from aif.cognitive.deep_utility import DeepUtilityBandit, features


class DeepUtilityTests(unittest.TestCase):
    def test_update_changes_action_probability_and_persists(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "aif.sqlite3"
            model = DeepUtilityBandit(path)
            x = features(confidence=0.8, ambiguity=0.1, risk=0.2,
                         actionable=True, chat=False, has_tools=True,
                         risk_tolerance=0.5)
            before = model.scores(x)["act"]
            model.update(x, "act", 1.0)
            after = model.scores(x)["act"]
            self.assertGreater(after, before)
            reloaded = DeepUtilityBandit(path)
            self.assertEqual(reloaded.updates, 1)
            self.assertGreater(reloaded.scores(x)["act"], before)


if __name__ == "__main__":
    unittest.main()
