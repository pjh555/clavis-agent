from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest.mock import patch

from aif.surfaces.accessibility import available, observe


class FakeNode:
    def __init__(self, children=(), *, visible=False, name=""):
        self.children = children
        self.visible = visible
        self.name = name
        self.reads = 0

    def get_child_count(self):
        return len(self.children)

    def get_child_at_index(self, index):
        self.reads += 1
        return self.children[index]

    def get_role_name(self):
        return "label"

    def get_name(self):
        return self.name

    def get_description(self):
        return ""

    def get_state_set(self):
        return SimpleNamespace(contains=lambda _state: self.visible)


class AccessibilityTests(unittest.TestCase):
    @staticmethod
    def fake_observe(root, **kwargs):
        atspi = SimpleNamespace(StateType=SimpleNamespace(SHOWING=1, VISIBLE=2))
        with patch("aif.surfaces.accessibility._desktop", return_value=(atspi, root)):
            return observe(**kwargs)

    def test_wide_hidden_tree_is_bounded_and_partial(self):
        branch = FakeNode([FakeNode() for _ in range(90)])
        desktop = FakeNode([branch] * 13)
        result = self.fake_observe(desktop, max_nodes=10)
        self.assertLessEqual(branch.reads + desktop.reads, 64)
        self.assertFalse(result["complete"])
        self.assertTrue(result["partial"])
        self.assertEqual(result["state"], "unknown")

    def test_cyclic_adapter_and_null_desktop_report_partial(self):
        branch = FakeNode()
        branch.children = [branch]
        result = self.fake_observe(FakeNode([branch]))
        self.assertFalse(result["complete"])
        self.assertGreater(result["truncated"], 0)
        result = self.fake_observe(None)
        self.assertFalse(result["ok"])
        self.assertEqual(result["state"], "unknown")

    def test_observation_contract(self):
        if not available():
            self.skipTest("AT-SPI is not available in this environment")
        result = observe(limit=2000, max_nodes=50)
        self.assertIn("ok", result)
        self.assertIn("text", result)
        self.assertIn("complete", result)
        self.assertIsInstance(result.get("nodes"), list)
        self.assertIn(result.get("state"), ("known", "absent", "unknown"))

    def test_role_filter_drill_down(self):
        if not available():
            self.skipTest("AT-SPI is not available in this environment")
        result = observe(limit=1000, max_nodes=50, role_filter="frame")
        self.assertEqual(result.get("role_filter"), "frame")
        self.assertIn("partial", result)


if __name__ == "__main__":
    unittest.main()
