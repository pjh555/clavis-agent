from __future__ import annotations

import unittest

from aif.terminal.voice_emotion import classify


class VoiceEmotionTests(unittest.TestCase):
    def test_text_emotion_hint(self):
        self.assertEqual(classify("太好了，操作成功")["emotion"], "happy")
        self.assertEqual(classify("小心，这里有风险")["emotion"], "concerned")
        self.assertEqual(classify("普通文本")["emotion"], "neutral")


if __name__ == "__main__":
    unittest.main()
