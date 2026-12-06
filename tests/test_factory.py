import unittest

from aif.cognitive.deepseek import DeepSeekProvider
from aif.cognitive.factory import build_provider, deepseek_extensions, provider_kind
from aif.cognitive.openai_compat import OpenAICompatibleProvider


class FactoryTests(unittest.TestCase):
    def test_provider_kind(self):
        self.assertEqual(provider_kind({"provider": "DeepSeek"}), "deepseek")
        self.assertEqual(provider_kind({"base_url": "https://api.deepseek.com/v1"}), "deepseek")
        self.assertEqual(provider_kind({"provider": "OpenAI"}), "openai")

    def test_extensions_from_config(self):
        values = deepseek_extensions({
            "deepseek": {
                "server_tools": {"deepseek_web_search": True,
                                 "deepseek_read_url": False},
                "safety_check": "low",
                "thinking": "disabled",
                "reasoning_effort": "max",
                "conversation_title": False,
                "latest_reminder": False,
            }
        })
        self.assertEqual(values["server_tools"], ["deepseek_web_search"])
        self.assertEqual(values["safety_check"], "low")
        self.assertEqual(values["thinking"], "disabled")
        self.assertEqual(values["reasoning_effort"], "max")
        self.assertFalse(values["title"])
        self.assertFalse(values["latest_reminder"])

    def test_build_deepseek_provider(self):
        provider = build_provider({
            "provider": "DeepSeek", "base_url": "https://api.deepseek.com/v1",
            "api_key": "k", "model": "deepseek-flash", "api_style": "messages",
            "deepseek": {"server_tools": ["deepseek_web_search"]},
        })
        self.assertIsInstance(provider, DeepSeekProvider)
        self.assertEqual(provider.style, "messages")
        self.assertEqual(provider.extensions["server_tools"], ["deepseek_web_search"])

    def test_build_openai_provider(self):
        provider = build_provider({"provider": "OpenAI", "base_url": "https://api.openai.com/v1",
                                   "api_key": "k", "model": "gpt", "api_style": "chat"})
        self.assertIsInstance(provider, OpenAICompatibleProvider)
        self.assertEqual(provider.kind, "openai")

    def test_overrides_for_fallback(self):
        provider = build_provider({
            "provider": "DeepSeek", "base_url": "https://api.deepseek.com/v1",
            "api_key": "primary", "model": "deepseek-flash", "api_style": "chat",
        }, base_url="http://127.0.0.1:11434/v1", api_key="", model="qwen",
           api_style="responses", timeout=30)
        self.assertEqual(provider.base_url, "http://127.0.0.1:11434/v1")
        self.assertEqual(provider.model, "qwen")
        self.assertEqual(provider.style, "responses")
        self.assertEqual(provider.timeout, 30)


if __name__ == "__main__":
    unittest.main()
