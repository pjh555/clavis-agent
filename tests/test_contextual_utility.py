from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from aif.cognitive.utility import UtilityPolicy, _context_key
from aif.cognitive.utility_learning import UtilityLearner
from aif.protocol import Intent, IntentKind


class ContextualUtilityTests(unittest.TestCase):
    def test_context_specific_feedback(self):
        with tempfile.TemporaryDirectory() as temp:
            learner = UtilityLearner(Path(temp) / "aif.sqlite3")
            context_a = "action:high:balanced"
            context_b = "chat:low:balanced"
            learner.observe("ask", accepted=True,
                            components={"ambiguity": 0.8}, context=context_a)
            self.assertGreater(learner.adjust("ask", {"ambiguity": 0.8},
                                              context=context_a),
                               learner.adjust("ask", {"ambiguity": 0.8},
                                              context=context_b))
            policy = UtilityPolicy(learner=learner)
            decision = policy.choose(
                text="处理一下",
                intent=Intent(kind=IntentKind.APP_TASK, confidence=0.4,
                              utterance="处理一下"),
                goal=None, ambiguity=0.8)
            self.assertEqual(decision.action, "ask")


if __name__ == "__main__":
    unittest.main()
