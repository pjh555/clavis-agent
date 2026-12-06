from __future__ import annotations

import unittest

from aif.surfaces.action_vocabulary import ACTIONS, labels, plan_for


class ActionVocabularyTests(unittest.TestCase):
    def test_labels_are_executable(self):
        result = labels("start_game", "record", "guide", "开黑")
        self.assertEqual(result, ("开始一局", "看战绩", "查攻略"))
        self.assertNotIn("开黑", result)

    def test_plan_for_real_tool(self):
        plan = plan_for("guide")
        self.assertIn("web_search", plan["tools"])
        self.assertTrue(plan["goal"])

    def test_unknown_action_has_no_plan(self):
        self.assertIsNone(plan_for("开黑"))
        self.assertIsNone(plan_for("量子速读"))

    def test_every_action_names_a_tool(self):
        for name, action in ACTIONS.items():
            self.assertTrue(action["tools"], f"{name} has no tool")
            self.assertTrue(action["label"], f"{name} has no label")
