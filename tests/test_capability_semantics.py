from __future__ import annotations

import unittest

from aif.capability_semantics import CapabilityRegistrySemantics


class CapabilitySemanticsTests(unittest.TestCase):
    def test_key_capabilities_have_semantics(self):
        registry = CapabilityRegistrySemantics.from_names(
            ["app_task", "web_search", "send_file_to_device", "run_shell"])
        app = registry.get("app_task")
        self.assertEqual(app.category, "control")
        self.assertTrue(app.side_effect)
        self.assertIn("android", app.resources)
        self.assertIn("app_state_changed", app.effects)
        self.assertEqual(registry.get("run_shell").risk, "high")
        self.assertFalse(registry.get("send_file_to_device").reversible)

    def test_block_is_planner_ready(self):
        registry = CapabilityRegistrySemantics.from_names(["app_task", "read_url"])
        block = registry.block(["app_task"])
        self.assertIn('"name": "app_task"', block)
        self.assertNotIn("read_url", block)


if __name__ == "__main__":
    unittest.main()
