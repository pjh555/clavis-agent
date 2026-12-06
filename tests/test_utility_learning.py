from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from aif.cognitive.utility import UtilityPolicy
from aif.cognitive.utility_learning import UtilityLearner
from aif.protocol import Intent, IntentKind


class UtilityLearningTests(unittest.TestCase):
    def test_feedback_changes_adjustment_and_chooses_action(self):
        with tempfile.TemporaryDirectory() as temp:
            learner = UtilityLearner(Path(temp) / "aif.sqlite3")
            before = learner.adjust("ask", {"ambiguity": 0.9})
            learner.observe("ask", accepted=True, components={"ambiguity": 0.9})
            after = learner.adjust("ask", {"ambiguity": 0.9})
            self.assertGreater(after, before)
            policy = UtilityPolicy(learner=learner)
            decision = policy.choose(
                text="处理一下",
                intent=Intent(kind=IntentKind.APP_TASK, confidence=0.45,
                              utterance="处理一下"),
                goal=None, ambiguity=0.9)
            self.assertEqual(decision.action, "ask")


if __name__ == "__main__":
    unittest.main()
