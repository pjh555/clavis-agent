from __future__ import annotations

import unittest

from aif.agents import AppAgentRunner, Blackboard
from aif.agents.base import AppAgent


class BlackboardTests(unittest.TestCase):
    def test_bounded_sections_and_recall(self):
        board = Blackboard(limit=3, clock=lambda: 100.0)
        for index in range(5):
            board.publish("observations", f"k{index}", {"n": index}, source="test")
        rows = board.recall("observations")
        self.assertEqual(len(rows), 3)
        self.assertEqual(rows[-1]["key"], "k4")
        self.assertEqual(rows[-1]["ts"], 100.0)
        self.assertEqual(board.recall("observations", "k2")[0]["key"], "k2")
        self.assertIn("context", board.snapshot())

    def test_runners_share_blackboard(self):
        board = Blackboard()
        game = AppAgentRunner(AppAgent("gaming", "gaming", ("开局",), "快", ("app_task",)))
        music = AppAgentRunner(AppAgent("music", "music", ("播放",), "慢", ("app_task",)))
        game.bind_blackboard(board)
        music.bind_blackboard(board)
        game.step({"key": "gaming", "name": "王者"}, {"functions": ["开局"]})
        music.step({"key": "music", "name": "QQ音乐"}, {"functions": ["播放"]})
        observed = {row["key"] for row in board.recall("observations")}
        self.assertIn("gaming", observed)
        self.assertIn("music", observed)
        contexts = {row["key"] for row in board.recall("context")}
        self.assertIn("gaming", contexts)
        self.assertIn("music", contexts)

    def test_unknown_section_rejected(self):
        board = Blackboard()
        with self.assertRaises(ValueError):
            board.publish("nope", "k", "v")
        self.assertEqual(board.recall("nope"), [])


if __name__ == "__main__":
    unittest.main()
