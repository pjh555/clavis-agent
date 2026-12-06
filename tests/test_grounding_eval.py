from __future__ import annotations

import unittest
from pathlib import Path

from aif.grounding import FixtureGrounding
from aif.grounding_eval import GroundingCase, compare, evaluate


class GroundingEvalTests(unittest.TestCase):
    def setUp(self):
        self.scene = FixtureGrounding(
            Path(__file__).resolve().parent / "fixtures/grounding_desktop.json"
        ).observe("desktop")

    def test_recall_miss_and_false_click(self):
        cases = [
            GroundingCase("save", self.scene, "保存", "save"),
            GroundingCase("cancel", self.scene, "取消", "cancel"),
            GroundingCase("ghost", self.scene, "删除", ""),
            GroundingCase("wrong", self.scene, "保存", "cancel"),
        ]
        result = evaluate(cases)
        self.assertEqual(result["total"], 4)
        self.assertEqual(result["recall"], 0.75)
        self.assertEqual(result["false_click_rate"], 0.25)

    def test_baseline_gate(self):
        current = {"recall": 0.9, "false_click_rate": 0.05}
        self.assertEqual(compare(current, {"recall": 0.9, "false_click_rate": 0.05}), [])
        self.assertTrue(compare(current, {"recall": 0.95, "false_click_rate": 0.05}))
        self.assertTrue(compare(current, {"recall": 0.9, "false_click_rate": 0.01}))


if __name__ == "__main__":
    unittest.main()
