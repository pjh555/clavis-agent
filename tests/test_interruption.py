from __future__ import annotations

import unittest

from aif.proactive.priority import InterruptionContext, InterruptionPolicy


class InterruptionTests(unittest.TestCase):
    def test_meeting_or_game_raises_cost(self):
        policy = InterruptionPolicy()
        normal = policy.assess(urgency=0.7, confidence=0.8,
                               context=InterruptionContext())
        game = policy.assess(urgency=0.7, confidence=0.8,
                             context=InterruptionContext(in_game=True))
        self.assertGreater(normal.score, game.score)

    def test_recent_interrupt_suppresses(self):
        policy = InterruptionPolicy(cooldown_seconds=120)
        context = InterruptionContext(last_interrupt_ts=1000, now=1050)
        self.assertFalse(policy.assess(urgency=0.5, confidence=0.5,
                                       context=context).allow)


if __name__ == "__main__":
    unittest.main()
