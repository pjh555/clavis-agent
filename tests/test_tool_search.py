from __future__ import annotations

import unittest

from aif.tool_search import ToolSearchIndex, merge_tools, spec_name


def spec(name: str, description: str = "") -> dict:
    return {"type": "function", "function": {
        "name": name, "description": description,
        "parameters": {"type": "object", "properties": {}}}}


class ToolSearchTests(unittest.TestCase):
    def setUp(self):
        self.index = ToolSearchIndex([
            spec("list_windows", "List desktop windows"),
            spec("echo", "custom test tool"),
            spec("android_swipe", "Swipe in the current Android app"),
            spec("office_insert_table", "Insert a table into a document"),
        ])

    def test_initial_exposes_core_and_custom_but_defers_optional(self):
        names = {spec_name(item) for item in self.index.initial()}
        self.assertIn("tool_search", names)
        self.assertIn("list_windows", names)
        self.assertIn("echo", names)
        self.assertNotIn("android_swipe", names)
        self.assertNotIn("office_insert_table", names)

    def test_search_returns_deferred_schema(self):
        matches = self.index.search("android swipe")
        self.assertEqual([spec_name(item) for item in matches],
                         ["android_swipe"])
        office = self.index.search("office table")
        self.assertEqual([spec_name(item) for item in office],
                         ["office_insert_table"])

    def test_preload_exposes_deferred_tool(self):
        names = {spec_name(item) for item in self.index.initial(
            preload=["android_swipe"])}
        self.assertIn("android_swipe", names)

    def test_allowlist_does_not_leak_other_tools(self):
        names = {spec_name(item) for item in self.index.initial(
            allowlist=["android_swipe"])}
        self.assertEqual(names, {"android_swipe"})

    def test_denylist_filters_initial(self):
        names = {spec_name(item) for item in self.index.initial(
            denylist=["echo"])}
        self.assertNotIn("echo", names)

    def test_preload_flag_in_spec_exposes_deferred_tool(self):
        raw = spec("android_swipe", "Swipe")
        raw["function"]["preload"] = True
        index = ToolSearchIndex([raw])
        self.assertIn("android_swipe",
                      {spec_name(item) for item in index.initial()})

    def test_merge_tools_is_deduplicated(self):
        current = [spec("echo")]
        merged = merge_tools(current, [spec("echo"), spec("android_swipe")])
        self.assertEqual([spec_name(item) for item in merged],
                         ["echo", "android_swipe"])


if __name__ == "__main__":
    unittest.main()
