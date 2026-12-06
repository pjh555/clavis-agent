from __future__ import annotations

import unittest

from aif.app_state import detect_app_state


class AppStateTests(unittest.TestCase):
    def test_game_lobby_and_download_blocker(self):
        state = detect_app_state(
            app="com.tencent.tmgp.sgame", activity=".SGameActivity",
            text="王者荣耀 大厅 开始游戏 排位 下载资源 确定",
            category="gaming")
        self.assertEqual(state.category, "gaming")
        self.assertIn(state.state, ("lobby", "update"))
        self.assertIn("download", state.blockers)
        self.assertIn("dismiss_blocker", state.actions)

    def test_matching_state(self):
        state = detect_app_state(
            app="game", activity=".Match", text="匹配中 预计 10 秒",
            category="gaming")
        self.assertEqual(state.state, "matching")
        self.assertIn("cancel_match", state.actions)

    def test_messaging_conversation(self):
        state = detect_app_state(
            app="chat", activity=".Chat", text="发送 输入消息 语音",
            category="messaging")
        self.assertEqual(state.state, "conversation")
        self.assertIn("reply", state.actions)


if __name__ == "__main__":
    unittest.main()
