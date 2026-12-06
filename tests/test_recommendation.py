from __future__ import annotations

import datetime as dt
import tempfile
import unittest
from pathlib import Path

from aif.surfaces.knowledge import UserKnowledgeBase
from aif.surfaces.recommendation import RecommendationEngine


class FakeActivity:
    def __init__(self, rows):
        self._rows = rows
        self.window_provider = lambda: {"app_id": "com.tencent.tmgp.speedmobile",
                                        "title": "QQ飞车"}

    def rows(self, hours):
        return list(self._rows)


class RecommendationTests(unittest.TestCase):
    def test_time_aware_game_recommendation(self):
        now = dt.datetime(2026, 11, 17, 21, 5).timestamp()
        rows = []
        for index in range(12):
            rows.append({
                "ts": int(now - 60 + index * 5),
                "kind": "app", "app_id": "com.tencent.tmgp.speedmobile",
                "title": "QQ飞车", "category": "gaming",
                "media_title": "", "media_artist": "", "url": "",
            })
        with tempfile.TemporaryDirectory() as temp:
            kb = UserKnowledgeBase(Path(temp) / "knowledge.sqlite3")
            engine = RecommendationEngine(FakeActivity(rows), kb,
                                          clock=lambda: now)
            result = engine.recommend(now=now)
            self.assertTrue(result["due"])
            self.assertTrue(result["suggestions"])
            self.assertEqual(result["suggestions"][0]["type"], "game")
            self.assertIn("QQ飞车", result["suggestions"][0]["title"])

    def test_recommendations_are_profile_based_not_history_replay(self):
        now = dt.datetime(2026, 11, 17, 21, 5).timestamp()
        rows = []
        for index in range(6):
            rows.append({
                "ts": int(now - 300 + index * 40), "kind": "app",
                "app_id": "qqmusic", "title": "QQ音乐", "category": "music",
                "media_title": "素颜", "media_artist": "许嵩", "url": "",
            })
        with tempfile.TemporaryDirectory() as temp:
            kb = UserKnowledgeBase(Path(temp) / "knowledge.sqlite3")
            engine = RecommendationEngine(FakeActivity(rows), kb, clock=lambda: now)
            result = engine.recommend(now=now)
            music = [item for item in result["suggestions"] if item.get("domain") == "music"]
            self.assertTrue(music)
            self.assertFalse(music[0]["title"].startswith("继续听"))
            self.assertIn("basis", music[0])
            self.assertGreater(music[0].get("novelty", 0), 0)

    def test_feedback_suppresses_dismissed_recommendation(self):
        now = dt.datetime(2026, 11, 17, 21, 5).timestamp()
        row = {"ts": int(now - 600), "kind": "app",
               "app_id": "com.tencent.tmgp.speedmobile", "title": "QQ飞车",
               "category": "gaming", "media_title": "", "media_artist": "",
               "url": ""}
        with tempfile.TemporaryDirectory() as temp:
            kb = UserKnowledgeBase(Path(temp) / "knowledge.sqlite3")
            engine = RecommendationEngine(FakeActivity([row]), kb,
                                          clock=lambda: now)
            first = engine.recommend(now=now)["suggestions"][0]
            kb.feedback(first["id"], "dismiss", domain=first.get("domain", "game"))
            second = engine.recommend(now=now)["suggestions"]
            self.assertFalse(any(item["id"] == first["id"] for item in second))


class CompanionRecommendationTests(unittest.TestCase):
    def engine(self, window, rows, **kwargs):
        class Activity:
            window_provider = lambda self: window

            def rows(self, hours):
                return list(rows)

        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        kb = UserKnowledgeBase(Path(temp.name) / "knowledge.sqlite3")
        return RecommendationEngine(Activity(), kb, clock=lambda: now, **kwargs)

    def test_music_companion_grounded_in_song(self):
        now = dt.datetime(2026, 11, 17, 21, 5).timestamp()
        rows = [{
            "ts": int(now - 120), "kind": "app", "app_id": "qqmusic",
            "title": "QQ音乐", "category": "music",
            "media_title": "素颜", "media_artist": "许嵩", "url": "",
        }]
        engine = self.engine({"app_id": "qqmusic", "title": "QQ音乐"}, rows, min_interval=0)
        result = engine.recommend(now=now)
        music = [item for item in result["suggestions"]
                 if item.get("strategy") == "music_together"]
        self.assertEqual(len(music), 1)
        self.assertIn("素颜", music[0]["title"])
        self.assertIn("许嵩", music[0]["goal"])
        self.assertIn("不要编造歌词", music[0]["goal"])
        self.assertEqual(result["companion"]["strategy"], "music_together")
        self.assertIn("素颜", result["companion"]["grounding"])
        self.assertTrue(result["live"]["now_playing"])

    def test_game_companion_replaces_generic_game_card(self):
        now = dt.datetime(2026, 11, 17, 21, 5).timestamp()
        rows = []
        for index in range(8):
            rows.append({
                "ts": int(now - 300 + index * 30), "kind": "app",
                "app_id": "com.tencent.tmgp.speedmobile", "title": "QQ飞车",
                "category": "gaming", "media_title": "", "media_artist": "", "url": "",
            })
        engine = self.engine({"app_id": "com.tencent.tmgp.speedmobile", "title": "QQ飞车"},
                             rows, min_interval=0)
        result = engine.recommend(now=now)
        games = [item for item in result["suggestions"] if item.get("domain") == "game"]
        self.assertEqual(len(games), 1)
        self.assertEqual(games[0]["strategy"], "game_together")
        self.assertIn("QQ飞车", games[0]["title"])

    def test_cooldown_suppresses_window_switch_spam(self):
        now = dt.datetime(2026, 11, 17, 21, 5).timestamp()
        rows = [{
            "ts": int(now), "kind": "app", "app_id": "com.tencent.tmgp.speedmobile",
            "title": "QQ飞车", "category": "gaming",
            "media_title": "", "media_artist": "", "url": "",
        }]
        engine = self.engine({"app_id": "com.tencent.tmgp.speedmobile", "title": "QQ飞车"},
                             rows, min_interval=900)
        first = engine.recommend(now=now)
        self.assertTrue(first["suggestions"])
        second = engine.recommend(now=now + 120)
        self.assertEqual(second["suggestions"], [])
        self.assertFalse(second["due"])

    def test_context_exposes_resolved_app(self):
        now = dt.datetime(2026, 11, 17, 21, 5).timestamp()
        engine = self.engine({"app_id": "ai.opencode.desktop", "title": "OpenCode"}, [],
                             min_interval=0)
        context = engine.recommend(now=now)["context"]
        self.assertEqual(context["app"]["name"], "OpenCode")
        self.assertEqual(context["app"]["category"], "coding")
        self.assertIn("edit", context["capabilities"])


if __name__ == "__main__":
    unittest.main()
