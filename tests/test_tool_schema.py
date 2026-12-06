from __future__ import annotations

import unittest

from aif.tool_schema import validate_tool_arguments


class ToolSchemaTests(unittest.TestCase):
    def test_required_type_enum_and_range(self):
        schema = {"type": "object", "required": ["x"], "properties": {
            "x": {"type": "integer", "minimum": 1, "maximum": 3},
            "mode": {"type": "string", "enum": ["a", "b"]}},
            "additionalProperties": False}
        self.assertTrue(validate_tool_arguments(schema, {}))
        self.assertTrue(validate_tool_arguments(schema, {"x": "bad"}))
        self.assertTrue(validate_tool_arguments(schema, {"x": 4}))
        self.assertTrue(validate_tool_arguments(schema, {"x": 1, "mode": "c"}))
        self.assertTrue(validate_tool_arguments(schema, {"x": 1, "extra": 2}))
        self.assertEqual(validate_tool_arguments(
            schema, {"x": 1, "mode": "a"}), [])

    def test_nested_array_and_pattern(self):
        schema = {"type": "object", "properties": {
            "items": {"type": "array", "minItems": 1, "items": {
                "type": "object", "required": ["name"], "properties": {
                    "name": {"type": "string", "pattern": "^[a-z]+$"}}}}}}
        self.assertEqual(validate_tool_arguments(
            schema, {"items": [{"name": "ok"}]}), [])
        self.assertTrue(validate_tool_arguments(
            schema, {"items": [{"name": "BAD"}]}))
        self.assertTrue(validate_tool_arguments(schema, {"items": []}))


if __name__ == "__main__":
    unittest.main()
