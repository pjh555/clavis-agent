from __future__ import annotations

import unittest

from aif.agents import (AppAgentRunner, reset_runners, runner_for,
                        runner_snapshots)
from aif.agents.base import AppAgent


class AppAgentRunnerTests(unittest.TestCase):
    def test_runner_keeps_namespaced_history(self):
        game = AppAgent("gaming", "gaming", ("开始一局",), "轻快", ("app_task",))
        music = AppAgent("music", "music", ("播放音乐",), "温和", ("app_task",))
        game_runner = AppAgentRunner(game)
        music_runner = AppAgentRunner(music)
        game_runner.step({"key": "gaming", "name": "王者荣耀"},
                         {"functions": ["开始一局"]})
        music_runner.step({"key": "music", "name": "QQ音乐"},
                          {"functions": ["播放音乐"]})
        self.assertEqual(game_runner.snapshot()["namespace"], "agent.gaming")
        self.assertEqual(music_runner.snapshot()["namespace"], "agent.music")
        self.assertEqual(game_runner.history[0]["namespace"], "agent.gaming")
        self.assertEqual(music_runner.history[0]["namespace"], "agent.music")
        self.assertEqual(len(game_runner.history), 1)
        self.assertEqual(game_runner.state, "idle")

    def test_runner_is_cached_per_agent_key(self):
        reset_runners()
        identity = {"key": "coding", "category": "coding", "name": "OpenCode"}
        first = runner_for(identity)
        second = runner_for(identity)
        self.assertIs(first, second)
        first.step(identity, {"functions": ["运行"]})
        self.assertTrue(runner_snapshots())
        reset_runners()
        self.assertFalse(runner_snapshots())

    def test_runner_handles_missing_perception(self):
        agent = AppAgent("generic", "other", ("我来处理",), "中性", ("app_task",))
        runner = AppAgentRunner(agent)
        self.assertIsNone(runner.step({"name": "x"}, None, None))
        self.assertEqual(runner.state, "idle")


if __name__ == "__main__":
    unittest.main()
