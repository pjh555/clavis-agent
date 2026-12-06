from __future__ import annotations

import unittest

from aif.agents import agent_for
from aif.surfaces.apps import resolve_app


class AppAgentTests(unittest.TestCase):
    def test_agent_lookup_by_category(self):
        identity = resolve_app({"app_id": "com.tencent.tmgp.sgame", "title": "王者荣耀"})
        self.assertEqual(agent_for(identity).key, "gaming")

    def test_agent_lookup_by_dict(self):
        self.assertEqual(agent_for({"key": "unknown_music", "category": "music"}).key,
                         "music")

    def test_unknown_uses_generic(self):
        self.assertEqual(agent_for({"key": "zzz", "category": "other"}).key, "generic")

    def test_suggestion_uses_observation(self):
        agent = agent_for({"category": "gaming"})
        suggestion = agent.suggest(
            type("I", (), {"name": "王者荣耀"})(),
            {"functions": ["开始一局", "看战绩"]}, {})
        self.assertEqual(suggestion.strategy, "game_coach")
        self.assertIn("开始一局", suggestion.message)
        self.assertGreaterEqual(suggestion.confidence, 0.7)

    def test_no_functions_no_suggestion(self):
        agent = agent_for({"category": "docs"})
        self.assertIsNone(agent.suggest(type("I", (), {"name": "WPS"})(), {}, {}))


if __name__ == "__main__":
    unittest.main()
