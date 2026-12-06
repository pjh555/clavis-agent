from __future__ import annotations

import datetime as dt
import tempfile
import time
import unittest
from pathlib import Path

from aif.surfaces.companion import AttentionEngine, CompanionRuntime, CompanionState
from aif.surfaces.knowledge import UserKnowledgeBase


class FakeActivity:
    def __init__(self, window, rows):
        self.window_provider = lambda: window
        self._rows = rows

    def rows(self, hours):
        return list(self._rows)


def row(ts, category, app_id="qqmusic", title="QQ音乐", media_title="", artist=""):
    return {"ts": int(ts), "kind": "app", "app_id": app_id, "title": title,
            "category": category, "media_title": media_title,
            "media_artist": artist, "url": ""}


class AttentionTests(unittest.TestCase):
    def setUp(self):
        self.engine = AttentionEngine(cooldown=1200)
        self.state = CompanionState()

    def test_quiet_hours(self):
        now = dt.datetime(2026, 11, 18, 2, 0).timestamp()
        decision = self.engine.decide(now=now, category="music", signature="a",
                                      session_seconds=60, state=self.state,
                                      has_subject=True)
        self.assertFalse(decision.should_speak)
        self.assertEqual(decision.reason, "quiet_hours")

    def test_deep_work_stays_quiet(self):
        now = dt.datetime(2026, 11, 18, 15, 0).timestamp()
        decision = self.engine.decide(now=now, category="coding", signature="a",
                                      session_seconds=20 * 60, state=self.state,
                                      has_subject=True)
        self.assertFalse(decision.should_speak)
        self.assertEqual(decision.reason, "deep_work")

    def test_tired_breaks_through_deep_work(self):
        now = dt.datetime(2026, 11, 18, 15, 0).timestamp()
        decision = self.engine.decide(now=now, category="coding", signature="a",
                                      session_seconds=65 * 60, state=self.state,
                                      has_subject=True)
        self.assertTrue(decision.should_speak)
        self.assertEqual(decision.expression, "concerned")

    def test_open_cooldown_prevents_rapid_switch_spam(self):
        now = dt.datetime(2026, 11, 18, 15, 0).timestamp()
        engine = AttentionEngine(cooldown=1200, open_cooldown=90)
        state = CompanionState(last_spoken_ts=now - 10)
        decision = engine.decide(now=now, category="gaming", signature="new",
                                 session_seconds=0, state=state,
                                 has_subject=True, event="app_open", app_key="other")
        self.assertFalse(decision.should_speak)
        self.assertEqual(decision.reason, "cooldown")

    def test_nothing_changed_and_cooldown(self):
        now = dt.datetime(2026, 11, 18, 15, 0).timestamp()
        self.state.last_signature = "same"
        decision = self.engine.decide(now=now, category="music", signature="same",
                                      session_seconds=60, state=self.state,
                                      has_subject=True)
        self.assertEqual(decision.reason, "nothing_changed")
        self.state.last_signature = "other"
        self.state.last_spoken_ts = now - 60
        decision = self.engine.decide(now=now, category="music", signature="new",
                                      session_seconds=60, state=self.state,
                                      has_subject=True)
        self.assertEqual(decision.reason, "cooldown")


class CompanionRuntimeTests(unittest.TestCase):
    def make(self, window, rows, now, cooldown=1200, open_cooldown=0):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        kb = UserKnowledgeBase(Path(temp.name) / "knowledge.sqlite3")
        runtime = CompanionRuntime(FakeActivity(window, rows), kb,
                                   state_dir=Path(temp.name) / "companion",
                                   cooldown=cooldown, open_cooldown=open_cooldown,
                                   clock=lambda: now)
        return runtime, kb, Path(temp.name)

    def test_music_proactive_message_is_grounded(self):
        now = dt.datetime(2026, 11, 18, 21, 5).timestamp()
        runtime, _, _ = self.make(
            {"app_id": "qqmusic", "title": "QQ音乐"},
            [row(now - 60, "music", media_title="素颜", artist="许嵩")],
            now, cooldown=0)
        result = runtime.tick(now=now)
        self.assertTrue(result["should_speak"])
        self.assertEqual(result["strategy"], "music_together")
        self.assertIn("素颜", result["message"])
        self.assertIn("许嵩", result["prompt"])
        self.assertEqual(result["expression"], "happy")
        self.assertIn("message_id", result)

    def test_cooldown_and_repetition_suppression(self):
        now = dt.datetime(2026, 11, 18, 21, 5).timestamp()
        runtime, _, _ = self.make(
            {"app_id": "qqmusic", "title": "QQ音乐"},
            [row(now - 60, "music", media_title="素颜", artist="许嵩")],
            now, cooldown=1200)
        first = runtime.tick(now=now)
        self.assertTrue(first["should_speak"])
        second = runtime.tick(now=now + 30)
        self.assertFalse(second["should_speak"])
        self.assertEqual(second["reason"], "cooldown")

    def test_game_proactive_and_feedback(self):
        now = dt.datetime(2026, 11, 18, 21, 5).timestamp()
        rows = [row(now - index * 60, "gaming",
                    app_id="com.tencent.tmgp.speedmobile", title="QQ飞车")
                for index in range(20)]
        runtime, _, _ = self.make(
            {"app_id": "com.tencent.tmgp.speedmobile", "title": "QQ飞车"}, rows,
            now, cooldown=0)
        result = runtime.tick(now=now)
        self.assertTrue(result["should_speak"])
        self.assertEqual(result["strategy"], "game_together")
        updated = runtime.feedback(result["message_id"], "accept")
        self.assertGreater(updated["state"]["affinity"], 0.30)

    def test_app_open_bypasses_cooldown_and_tracks_app(self):
        now = dt.datetime(2026, 11, 18, 15, 0).timestamp()
        window = {"app_id": "com.google.Chrome", "title": "新窗口", "pid": 0}
        runtime, _, _ = self.make(window, [], now, cooldown=1200)
        first = runtime.tick(now=now, window=window, event="app_open")
        self.assertTrue(first["should_speak"])
        self.assertEqual(first["reason"], "app_open")
        self.assertEqual(first["strategy"], "app_open")
        self.assertIn("Chrome", first["message"])
        second = runtime.tick(now=now + 1, window=window, event="app_open")
        self.assertFalse(second["should_speak"])
        self.assertEqual(second["reason"], "same_app")

    def test_new_document_in_same_app_can_speak_again(self):
        now = dt.datetime(2026, 11, 18, 15, 0).timestamp()
        first_window = {"app_id": "wps", "title": "周报.docx", "pid": 0}
        second_window = {"app_id": "wps", "title": "方案.pptx", "pid": 0}
        runtime, _, _ = self.make(first_window, [], now, cooldown=1200)
        self.assertTrue(runtime.tick(now=now, window=first_window,
                                     event="app_open")["should_speak"])
        result = runtime.tick(now=now + 1, window=second_window, event="app_open")
        self.assertTrue(result["should_speak"])
        self.assertEqual(result["reason"], "app_open")

    def test_composer_overrides_template(self):
        now = dt.datetime(2026, 11, 18, 15, 0).timestamp()
        window = {"app_id": "com.google.Chrome", "title": "新窗口", "pid": 0}
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        kb = UserKnowledgeBase(Path(temp.name) / "knowledge.sqlite3")
        runtime = CompanionRuntime(
            FakeActivity(window, []), kb, state_dir=Path(temp.name) / "companion",
            cooldown=0, clock=lambda: now,
            composer=lambda payload: {"message": "模型生成的具体招呼", "expression": "cheerful"})
        result = runtime.tick(now=now, window=window, event="app_open")
        self.assertEqual(result["message"], "模型生成的具体招呼")
        self.assertEqual(result["expression"], "cheerful")

    def test_situation_is_passed_to_composer(self):
        now = dt.datetime(2026, 11, 18, 15, 0).timestamp()
        window = {"app_id": "com.tencent.tmgp.sgame", "title": "王者荣耀", "pid": 0}
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        kb = UserKnowledgeBase(Path(temp.name) / "knowledge.sqlite3")
        seen = {}

        def composer(payload):
            seen["situation"] = payload.get("situation")
            seen["grounding"] = payload.get("grounding")
            return {"message": "这局看起来不错", "expression": "cheer"}

        runtime = CompanionRuntime(
            FakeActivity(window, []), kb, state_dir=Path(temp.name) / "companion",
            cooldown=0, clock=lambda: now, composer=composer,
            situation_provider=lambda _: {"summary": "屏幕文字：胜利"})
        result = runtime.tick(now=now, window=window, event="app_open")
        self.assertTrue(result["should_speak"])
        self.assertEqual(seen["situation"]["summary"], "屏幕文字：胜利")
        self.assertIn("当前应用状态", seen["grounding"])
        self.assertIn("胜利", result["situation"]["summary"])

    def test_digest_is_verifiable_and_written(self):
        now = dt.datetime(2026, 11, 18, 21, 5).timestamp()
        runtime, _, root = self.make(
            {"app_id": "qqmusic", "title": "QQ音乐"},
            [row(now - 60, "music", media_title="素颜", artist="许嵩")],
            now, cooldown=0)
        result = runtime.digest(hours=24)
        self.assertEqual(result["days"], 1)
        text = Path(result["files"][0]).read_text(encoding="utf-8")
        self.assertIn("来源：activity.sqlite3", text)
        self.assertIn("素颜", text)
        self.assertIn("qqmusic", text)


if __name__ == "__main__":
    unittest.main()
