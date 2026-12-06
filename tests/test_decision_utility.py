from __future__ import annotations

import unittest

from aif.cognitive.utility import UtilityPolicy
from aif.protocol import Intent, IntentKind


class UtilityPolicyTests(unittest.TestCase):
    def setUp(self):
        self.policy = UtilityPolicy()

    def test_confident_action_chooses_act(self):
        decision = self.policy.choose(
            text="打开设置",
            intent=Intent(kind=IntentKind.OPEN_APP, confidence=0.95,
                          utterance="打开设置"),
            goal=None, ambiguity=0.0, risk_tolerance=0.5)
        self.assertEqual(decision.action, "act")

    def test_high_ambiguity_prefers_ask(self):
        decision = self.policy.choose(
            text="处理一下",
            intent=Intent(kind=IntentKind.APP_TASK, confidence=0.45,
                          utterance="处理一下"),
            goal=None, ambiguity=0.9, risk_tolerance=0.5)
        self.assertEqual(decision.action, "ask")

    def test_chat_prefers_respond(self):
        decision = self.policy.choose(
            text="这个应用是做什么的",
            intent=Intent(kind=IntentKind.CHAT, confidence=0.9,
                          utterance="这个应用是做什么的"),
            goal=None)
        self.assertEqual(decision.action, "respond")


if __name__ == "__main__":
    unittest.main()
