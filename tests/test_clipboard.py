from __future__ import annotations

import unittest
from types import SimpleNamespace

from aif.surfaces.clipboard import ClipboardAnalyzer, detect_kind, is_secret


class FakeProvider:
    name = "fake"

    def __init__(self, text="This is a URL."):
        self.text = text
        self.requests = []

    def complete(self, request):
        self.requests.append(request)
        return SimpleNamespace(text=self.text, model="fake-1")


class ClipboardTests(unittest.TestCase):
    def test_kind_detection(self):
        self.assertEqual(detect_kind("https://example.com/a"), "url")
        self.assertEqual(detect_kind("a@example.com"), "email")
        self.assertEqual(detect_kind("#ff00aa"), "color")
        self.assertEqual(detect_kind('{"a": 1}'), "json")
        self.assertEqual(detect_kind("def hello():\n    pass"), "code")
        self.assertEqual(detect_kind("hello world"), "text")

    def test_secret_detection(self):
        self.assertTrue(is_secret("api_key = sk-abcdefghijklmnopqrstuvwxyz"))
        self.assertTrue(is_secret("password: hunter2"))
        self.assertFalse(is_secret("hello world"))

    def test_secret_is_not_sent_to_model(self):
        provider = FakeProvider()
        analyzer = ClipboardAnalyzer(provider_getter=lambda: provider)
        result = analyzer.analyze("password: hunter2")
        self.assertTrue(result["secret"])
        self.assertEqual(provider.requests, [])
        self.assertEqual(result["kind"], "text")

    def test_url_analysis_uses_model_and_actions(self):
        provider = FakeProvider("A link to an example page.")
        analyzer = ClipboardAnalyzer(provider_getter=lambda: provider)
        result = analyzer.analyze("https://example.com/a")
        self.assertEqual(result["kind"], "url")
        self.assertEqual(result["summary"], "A link to an example page.")
        self.assertEqual(result["engine"], "fake")
        self.assertEqual(result["actions"][0]["type"], "open_url")
        self.assertEqual(len(provider.requests), 1)

    def test_json_actions(self):
        analyzer = ClipboardAnalyzer(provider_getter=None)
        result = analyzer.analyze('{"a": 1}')
        self.assertEqual(result["kind"], "json")
        self.assertTrue(any(action["type"] == "copy" for action in result["actions"]))

    def test_empty(self):
        result = ClipboardAnalyzer().analyze("  ")
        self.assertFalse(result["ok"])


if __name__ == "__main__":
    unittest.main()
