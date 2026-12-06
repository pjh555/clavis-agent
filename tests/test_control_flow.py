from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from aif.control_flow import ControlSessionStore, start_session


class ControlFlowTests(unittest.TestCase):
    def test_session_advances_and_persists(self):
        with tempfile.TemporaryDirectory() as temp:
            store = ControlSessionStore(Path(temp) / "aif.sqlite3")
            session = start_session("start", "game", "android", [
                {"id": "close", "instruction": "close"}, {"id": "start", "instruction": "start"}])
            store.save(session)
            self.assertEqual(session.current().directive["id"], "close")
            session.advance(ok=True)
            self.assertEqual(session.current().directive["id"], "start")
            session.advance(ok=True)
            self.assertEqual(session.status, "done")
            store.save(session)
            loaded = store.load(session.session_id)
            self.assertEqual(loaded.status, "done")
            self.assertEqual(len(loaded.steps), 2)

    def test_record_done_and_find_latest(self):
        with tempfile.TemporaryDirectory() as temp:
            store = ControlSessionStore(Path(temp) / "aif.sqlite3")
            session = start_session("开始游戏", "game", "android", [])
            session.baseline = {"ocr_text": "大厅"}
            session.record_done({"id": "close", "target": "X"}, {"ok": True})
            store.save(session)
            found = store.find_latest(goal="开始游戏", platform="android",
                                      app="game")
            self.assertIsNotNone(found)
            self.assertEqual(found.steps[0].status, "done")
            self.assertEqual(found.baseline["ocr_text"], "大厅")

    def test_failure_can_be_resumed(self):
        session = start_session("开始游戏", "game", "android", [])
        first = session.record_failure("tap failed", {"id": "close", "target": "X"})
        self.assertEqual(first.attempts, 1)
        self.assertEqual(session.status, "running")
        session.record_failure("tap failed again", {"id": "close", "target": "X"})
        self.assertEqual(session.status, "failed")
        self.assertTrue(session.resume())
        self.assertEqual(session.status, "running")

    def test_failure_and_rollback(self):
        session = start_session("x", "app", "android", [
            {"id": "a"}, {"id": "b"}])
        session.advance(ok=True)
        session.advance(ok=False, error="boom")
        self.assertEqual(session.status, "failed")
        session.rollback()
        self.assertEqual(session.status, "rolled_back")
        self.assertTrue(all(step.status != "done" for step in session.steps))


if __name__ == "__main__":
    unittest.main()
