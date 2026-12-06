from __future__ import annotations

import unittest

from aif.redact import (
    REDACTED, level, redact_mapping, redact_text, redact_value, set_level,
)


class RedactTextTests(unittest.TestCase):
    def tearDown(self):
        set_level("standard")

    def test_api_key_and_bearer_are_removed(self):
        text = "key=sk-abcdefghijklmnop1234 Authorization: Bearer abc.def.ghi"
        result = redact_text(text)
        self.assertNotIn("sk-abcdefghijklmnop1234", result)
        self.assertNotIn("abc.def.ghi", result)
        self.assertIn(REDACTED, result)

    def test_query_secret_and_userinfo_are_removed(self):
        text = "https://user:pass@example.com/a?token=secretvalue&x=1"
        result = redact_text(text)
        self.assertNotIn("user:pass", result)
        self.assertNotIn("secretvalue", result)
        self.assertIn("token=" + REDACTED, result)

    def test_key_value_and_password_sentence(self):
        result = redact_text("api_key=abc12345 my password is hunter2")
        self.assertNotIn("abc12345", result)
        self.assertNotIn("hunter2", result)

    def test_private_key_block_is_removed(self):
        text = ("-----BEGIN PRIVATE KEY-----\nMIIabc\n"
                "-----END PRIVATE KEY-----")
        result = redact_text(text)
        self.assertNotIn("MIIabc", result)
        self.assertIn("REDACTED_PRIVATE_KEY", result)

    def test_normal_text_is_unchanged(self):
        text = "Open the settings window and search for wifi"
        self.assertEqual(redact_text(text), text)

    def test_off_level_keeps_original(self):
        set_level("off")
        text = "api_key=abc12345"
        self.assertEqual(redact_text(text), text)

    def test_strict_level_removes_long_hex(self):
        set_level("strict")
        text = "digest " + "a" * 40
        self.assertNotIn("a" * 40, redact_text(text))


class RedactValueTests(unittest.TestCase):
    def tearDown(self):
        set_level("standard")

    def test_sensitive_keys_replace_whole_value(self):
        value = {"password": "hunter2", "api_key": "sk-abcdefghijklmnop1234",
                 "model": "deepseek-flash"}
        result = redact_value(value)
        self.assertEqual(result["password"], REDACTED)
        self.assertEqual(result["api_key"], REDACTED)
        self.assertEqual(result["model"], "deepseek-flash")

    def test_nested_and_list_values_are_redacted(self):
        value = {"outer": [{"token": "abc12345"}, {"command": "export TOKEN=xyz"}]}
        result = redact_value(value)
        self.assertEqual(result["outer"][0]["token"], REDACTED)
        self.assertNotIn("xyz", result["outer"][1]["command"])
        self.assertIsInstance(result["outer"], list)

    def test_bytes_are_replaced_with_length(self):
        result = redact_value({"blob": b"secret-bytes"})
        self.assertEqual(result["blob"], "[bytes 12]")

    def test_long_strings_are_truncated(self):
        result = redact_value({"text": "x" * 50}, max_string=10)
        self.assertTrue(result["text"].startswith("x" * 10))
        self.assertIn("truncated", result["text"])

    def test_mapping_helper_returns_dict(self):
        result = redact_mapping({"authorization": "Bearer abcdefgh"})
        self.assertEqual(result["authorization"], REDACTED)

    def test_cycle_is_reported_not_recursed(self):
        value = {}
        value["self"] = value
        result = redact_value(value)
        self.assertEqual(result["self"], "[CYCLE]")

    def test_level_accessor(self):
        self.assertEqual(set_level("strict"), "strict")
        self.assertEqual(level(), "strict")
        self.assertEqual(set_level("bogus"), "standard")


if __name__ == "__main__":
    unittest.main()
