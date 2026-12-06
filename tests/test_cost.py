from __future__ import annotations

import unittest

from aif.cost import CostTracker


class CostTrackerTests(unittest.TestCase):
    def test_calculate_and_apply(self):
        tracker = CostTracker.from_config({"aif": {"cost": {
            "default_model": "chat",
            "prices": {"chat": {
                "prompt_per_1k": 0.01,
                "completion_per_1k": 0.02,
                "cached_per_1k": 0.001,
            }},
        }}})
        usage = {"prompt_tokens": 1500, "completion_tokens": 500,
                 "cached_tokens": 500, "total_tokens": 2000}
        # 1000 billable prompt * 0.01 / 1000 + 500 cached * 0.001 / 1000
        # + 500 completion * 0.02 / 1000
        self.assertAlmostEqual(tracker.calculate(usage), 0.0205)
        metrics = tracker.apply({"usage": usage})
        self.assertEqual(metrics["cost_model"], "chat")
        self.assertAlmostEqual(metrics["cost_usd"], 0.0205)

    def test_missing_price_is_zero(self):
        tracker = CostTracker()
        self.assertEqual(tracker.calculate({"prompt_tokens": 1000}), 0.0)


if __name__ == "__main__":
    unittest.main()
