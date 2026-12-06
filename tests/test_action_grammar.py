from __future__ import annotations

import unittest

from aif.surfaces.action_grammar import parse_intent


class ActionGrammarTests(unittest.TestCase):
    def test_howto_uses_app_reference(self):
        intent = parse_intent("王者怎么玩", app_name="王者荣耀", app_category="gaming")
        self.assertIsNotNone(intent)
        self.assertEqual(intent.verb, "howto")
        self.assertEqual(intent.app_ref, "王者荣耀")
        self.assertEqual(intent.slots["topic"], "王者荣耀")

    def test_open_and_play(self):
        opened = parse_intent("打开QQ音乐", app_category="music")
        self.assertEqual(opened.verb, "open")
        self.assertEqual(opened.slots["query"], "QQ音乐")
        played = parse_intent("播放许嵩的歌", app_category="music")
        self.assertEqual(played.verb, "play")

    def test_search_and_screenshot(self):
        self.assertEqual(parse_intent("搜索天气").verb, "search")
        self.assertEqual(parse_intent("截个图").verb, "screenshot")

    def test_annotate_only_for_documents(self):
        self.assertIsNone(parse_intent("总结当前页面", app_category="gaming"))
        doc = parse_intent("总结当前页面", app_category="docs")
        self.assertEqual(doc.verb, "annotate")

    def test_unmatched_returns_none(self):
        self.assertIsNone(parse_intent("你好"))

    def test_installed_name_used_as_reference(self):
        intent = parse_intent("打开王者荣耀", installed_names=("王者荣耀",))
        self.assertEqual(intent.app_ref, "王者荣耀")
        weak = parse_intent("怎么玩")
        self.assertLess(weak.confidence, 0.9)


if __name__ == "__main__":
    unittest.main()
