from __future__ import annotations

import unittest

from aif.surfaces.intent import IntentSuggestionService


class ProactiveIntentTests(unittest.TestCase):
    def setUp(self):
        self.service = IntentSuggestionService()

    def actions(self, text, **kwargs):
        return [item["action"] for item in self.service.suggest(text, **kwargs)["proposals"]]

    def test_url_prefers_summary(self):
        actions = self.actions("https://example.com/a")
        self.assertEqual(actions[0], "summarize_url")

    def test_code_prefers_explain(self):
        actions = self.actions("def hello():\n    return 1")
        self.assertIn("explain", actions)
        self.assertIn("review", actions)

    def test_error_prefers_explain(self):
        actions = self.actions("Traceback (most recent call last):\nValueError: bad")
        self.assertEqual(actions[0], "explain")
        self.assertIn("fix", actions)

    def test_long_text_prefers_summary(self):
        actions = self.actions("这是一段很长的说明。" * 30)
        self.assertIn("summarize", actions)
        self.assertIn("translate", actions)

    def test_secret_never_suggests(self):
        result = self.service.suggest("api_key = sk-abcdefghijklmnopqrstuvwxyz")
        self.assertTrue(result["secret"])
        self.assertEqual(result["proposals"], [])

    def test_browser_context_boosts_summary(self):
        result = self.service.suggest("Some article text " * 20, app="firefox",
                                      title="Example article")
        self.assertEqual(result["proposals"][0]["action"], "summarize")
        self.assertIn("浏览器", result["proposals"][0]["reason"])

    def test_terminal_context_boosts_explain(self):
        result = self.service.suggest("error: command failed", app="kitty")
        self.assertEqual(result["proposals"][0]["action"], "explain")
        self.assertIn("终端", result["proposals"][0]["reason"])

    def test_length_hint_promotes_long_summary(self):
        result = self.service.suggest("short preview only", length=1200, multiline=True,
                                      app="google-chrome")
        actions = [item["action"] for item in result["proposals"]]
        self.assertIn("summarize", actions)
        self.assertIn("summarize_app", actions)

    def test_short_text(self):
        actions = self.actions("hello")
        self.assertIn("translate", actions)
        self.assertIn("ask", actions)


if __name__ == "__main__":
    unittest.main()
