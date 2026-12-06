from __future__ import annotations

import unittest

from aif.terminal.failure import classify_failure


class FailureClassificationTests(unittest.TestCase):
    def test_categories(self):
        cases = {
            "权限未开启": "permission",
            "等待用户确认": "confirmation",
            "command timeout": "timeout",
            "provider api_key missing": "provider",
            "network offline": "network",
            "缺少参数": "validation",
            "adb device not found": "tool",
            "something odd": "unknown",
        }
        for message, expected in cases.items():
            self.assertEqual(classify_failure(message), expected, message)

    def test_empty_error(self):
        self.assertEqual(classify_failure(None), "none")
        self.assertEqual(classify_failure(""), "none")


if __name__ == "__main__":
    unittest.main()
