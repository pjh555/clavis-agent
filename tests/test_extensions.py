from __future__ import annotations

import unittest

from aif.terminal.extensions import ExtensionPolicy


class ExtensionPolicyTests(unittest.TestCase):
    def test_default_denies_mcp_tools(self):
        policy = ExtensionPolicy(lambda: {})
        self.assertFalse(policy.allows("mcp__mobile-mcp__mobile_take_screenshot"))
        self.assertTrue(policy.allows("list_windows"))

    def test_allowlist_enables_read_only_tool(self):
        config = {"extensions": {"allowed_tools": [
            "mcp__mobile-mcp__mobile_take_screenshot"]}}
        policy = ExtensionPolicy(lambda: config)
        self.assertTrue(policy.allows("mcp__mobile-mcp__mobile_take_screenshot"))
        self.assertFalse(policy.allows("mcp__other__tool"))

    def test_write_tools_are_refused_even_when_listed(self):
        config = {"extensions": {"allowed_tools": [
            "mcp__server__delete_file", "mcp__server__send_message"]}}
        policy = ExtensionPolicy(lambda: config)
        self.assertFalse(policy.allows("mcp__server__delete_file"))
        self.assertFalse(policy.allows("mcp__server__send_message"))


if __name__ == "__main__":
    unittest.main()
