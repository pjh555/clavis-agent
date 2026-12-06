from __future__ import annotations

import unittest

from aif.surfaces.app_perception import functions_from_text, perceive_app
from aif.surfaces.apps import resolve_app


class AppPerceptionTests(unittest.TestCase):
    def test_functions_from_real_game_ui(self):
        text = "开始匹配 排位赛 战绩 英雄 出装 设置"
        functions = functions_from_text(text)
        self.assertIn("开始对局", functions)
        self.assertIn("查看战绩", functions)
        self.assertIn("查英雄出装", functions)

    def test_music_ui_functions(self):
        functions = functions_from_text("播放 下一首 歌词 歌单")
        self.assertEqual(functions[:2], ["播放/切歌", "看歌词"])

    def test_fallback_is_marked_as_low_confidence(self):
        identity = resolve_app({"app_id": "wps", "title": ""})
        perception = perceive_app(identity, affordances=[], ocr_text="")
        self.assertTrue(perception.functions)
        self.assertLess(perception.confidence, 0.6)
        self.assertEqual(perception.source, "rules")

    def test_model_refines_functions(self):
        identity = resolve_app({"app_id": "com.tencent.tmgp.sgame", "title": ""})
        perception = perceive_app(
            identity, affordances=["开始匹配"], ocr_text="",
            model_fn=lambda prompt: {"functions": ["开始排位"], "summary": "开始排位"})
        self.assertEqual(perception.functions, ["开始排位"])
        self.assertEqual(perception.source, "model")
        self.assertGreaterEqual(perception.confidence, 0.85)

    def test_self_referential_screen_noise_is_removed(self):
        identity = resolve_app({"app_id": "com.tencent.tmgp.sgame", "title": ""})
        perception = perceive_app(
            identity,
            ocr_text="OpenCode 翻译OpenCode相关内容\n开始匹配\n排位赛",
            model_fn=lambda prompt: {"functions": ["翻译OpenCode相关内容"],
                                     "summary": "翻译"})
        self.assertNotIn("OpenCode", " ".join(perception.functions))
        self.assertTrue(any("对局" in item for item in perception.functions))
        self.assertNotIn("OpenCode", perception.evidence["ocr"])

    def test_evidence_is_recorded(self):
        identity = resolve_app({"app_id": "qqmusic", "title": ""})
        perception = perceive_app(identity, affordances=["播放"], ocr_text="素颜 许嵩")
        self.assertIn("播放", perception.evidence["affordances"])
        self.assertIn("素颜", perception.evidence["ocr"])


if __name__ == "__main__":
    unittest.main()
