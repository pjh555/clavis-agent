from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from aif.surfaces.activity import ActivityRecorder, classify
from aif.surfaces.knowledge import UserKnowledgeBase


class ActivityTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.window = {"app_id": "com.tencent.tmgp.speedmobile",
                       "title": "QQ飞车"}
        self.media = {"title": "素颜", "artist": "许嵩", "status": "playing"}

    def tearDown(self):
        self.temp.cleanup()

    def test_categories(self):
        self.assertEqual(classify("code", "main.py"), "coding")
        self.assertEqual(classify("com.tencent.tmgp.speedmobile", ""), "gaming")
        self.assertEqual(classify("wechat", ""), "messaging")

    def test_summary_and_recommendation(self):
        recorder = ActivityRecorder(
            self.root / "activity.sqlite3",
            window_provider=lambda: self.window,
            media_provider=lambda: self.media,
            name_resolver=lambda value: "QQ飞车" if "speedmobile" in value else value,
        )
        recorder._sample()
        recorder._insert(now=1, kind="app", app_id="x", title="x",
                         category="gaming", media_title="素颜", media_artist="许嵩")
        summary = recorder.summary(24)
        self.assertGreater(summary["events"], 0)
        self.assertIn("gaming", summary["categories"])
        recommendation = recorder.recommendations(3)
        titles = [item["title"] for item in recommendation["suggestions"]]
        self.assertTrue(any("QQ飞车" in title for title in titles))


class KnowledgeTests(unittest.TestCase):
    def test_profile_and_questions(self):
        with tempfile.TemporaryDirectory() as temp:
            kb = UserKnowledgeBase(Path(temp) / "knowledge.sqlite3")
            self.assertTrue(kb.remember("火锅", domain="food")["ok"])
            self.assertTrue(kb.remember("王者荣耀", domain="game")["ok"])
            profile = kb.profile()
            self.assertEqual(profile["domains"]["food"], ["火锅"])
            self.assertIn("王者荣耀", profile["domains"]["game"])
            questions = kb.preference_summary()["questions"]
            self.assertTrue(all(item["domain"] not in ("food", "game")
                                for item in questions))
            self.assertTrue(kb.search("火锅"))

    def test_ingest_preference(self):
        with tempfile.TemporaryDirectory() as temp:
            kb = UserKnowledgeBase(Path(temp) / "knowledge.sqlite3")
            facts = kb.ingest("我最近想吃火锅")
            self.assertTrue(facts)
            self.assertEqual(kb.profile()["domains"]["food"][0], "火锅")


if __name__ == "__main__":
    unittest.main()
