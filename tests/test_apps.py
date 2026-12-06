from __future__ import annotations

import os
import unittest

from aif.surfaces.apps import clean_app_id, classify, describe_app, resolve_app


class AppResolutionTests(unittest.TestCase):
    def test_curated_app_id(self):
        identity = resolve_app({"app_id": "com.tencent.tmgp.speedmobile", "title": ""})
        self.assertEqual(identity.name, "QQ飞车")
        self.assertEqual(identity.category, "gaming")
        self.assertEqual(identity.companion, "game_together")
        self.assertIn("match", identity.capabilities)
        self.assertEqual(identity.source, "curated")
        self.assertGreaterEqual(identity.confidence, 0.9)

    def test_title_content_outranks_browser_container(self):
        identity = resolve_app({"app_id": "com.google.Chrome", "title": "bilibili - 视频"})
        self.assertEqual(identity.category, "video")
        self.assertEqual(identity.companion, "video_together")
        self.assertIn("play", identity.capabilities)

    def test_desktop_entry_fallback(self):
        installed = [{"id": "mystery-tool.desktop", "name": "Mystery工具",
                      "command": "mystery-tool", "startup_wm_class": "MysteryTool"}]
        identity = resolve_app({"app_id": "mystery-tool", "title": ""}, installed)
        self.assertEqual(identity.name, "Mystery工具")
        self.assertEqual(identity.source, "desktop")
        self.assertEqual(identity.category, "other")

    def test_unknown_window_is_low_confidence(self):
        identity = resolve_app({"app_id": "", "title": ""})
        self.assertEqual(identity.source, "window")
        self.assertEqual(identity.category, "other")
        self.assertEqual(identity.confidence, 0.0)

    def test_clean_app_id(self):
        self.assertEqual(clean_app_id("ai.opencode.desktop"), "OpenCode")
        self.assertEqual(clean_app_id("com.google.Chrome"), "Chrome")
        self.assertEqual(clean_app_id("com.tencent.tmgp.speedmobile"), "QQ飞车")

    def test_describe_app_names_real_capabilities(self):
        text = describe_app(resolve_app({"app_id": "qqmusic", "title": ""}))
        self.assertIn("QQ音乐", text)
        self.assertIn("播放", text)
        self.assertIn("歌词", text)

    def test_process_evidence_from_pid(self):
        identity = resolve_app({"app_id": "unknown-app", "title": "",
                                "pid": os.getpid()})
        signals = {item["signal"] for item in identity.as_dict()["evidence"]}
        self.assertIn("process", signals)
        self.assertEqual(identity.source, "process")
        self.assertIn("识别依据", describe_app(identity))

    def test_desktop_kate_is_recognized(self):
        identity = resolve_app({"app_id": "org.kde.kate", "title": "main.py - Kate", "pid": 0})
        self.assertEqual(identity.category, "coding")
        self.assertGreaterEqual(identity.confidence, 0.9)

    def test_mpris_player_is_recognized(self):
        identity = resolve_app({"app_id": "org.quickshell", "title": "",
                                "mpris": [{"identity": "spotify", "playerName": "Spotify"}]})
        self.assertEqual(identity.name, "Spotify")
        self.assertEqual(identity.category, "music")
        self.assertIn("mpris", [item["signal"] for item in identity.as_dict()["evidence"]])

    def test_multiple_agering_providers_raise_confidence(self):
        entry = {"id": "wps.desktop", "name": "WPS", "command": "wps", "path": ""}
        identity = resolve_app({"app_id": "wps", "title": "周报.docx", "pid": 0}, [entry])
        self.assertGreaterEqual(identity.confidence, 0.9)

    def test_android_foreground_package_is_used(self):
        identity = resolve_app({"app_id": "org.quickshell", "title": "",
                                "android_package": "com.tencent.tmgp.sgame"})
        self.assertEqual(identity.name, "王者荣耀")
        self.assertEqual(identity.category, "gaming")
        self.assertGreaterEqual(identity.confidence, 0.9)

    def test_wrapper_process_does_not_override_real_app(self):
        # A game launched through a wrapper (e.g. droidloom/terminal) must keep
        # its real identity even when the wrapper's desktop entry is found.
        entry = {"id": "Alacritty.desktop", "name": "Alacritty",
                 "command": "alacritty", "path": ""}
        identity = resolve_app({"app_id": "com.tencent.tmgp.sgame",
                                "title": "王者荣耀", "pid": os.getpid()}, [entry])
        self.assertEqual(identity.name, "王者荣耀")
        self.assertEqual(identity.category, "gaming")

    def test_desktop_categories_classify_unknown_app(self):
        entry = {"id": "mystery.desktop", "name": "Mystery",
                 "command": "mystery", "path": ""}
        # No curated regex match: title hint still supplies the category.
        identity = resolve_app({"app_id": "mystery", "title": "游戏 - Mystery"}, [entry])
        self.assertEqual(identity.category, "gaming")
        self.assertEqual(identity.source, "desktop")

    def test_verbs_are_all_executable(self):
        from aif.surfaces.action_vocabulary import ACTIONS

        allowed = {action["label"] for action in ACTIONS.values()}
        for profile in resolve_app.__globals__["_CURATED"]:
            verbs = profile[5]
            for verb in verbs:
                self.assertIn(verb, allowed, f"unsupported verb: {verb}")

    def test_classify_backward_compatible(self):
        self.assertEqual(classify("code", "main.py"), "coding")
        self.assertEqual(classify("com.tencent.tmgp.speedmobile", ""), "gaming")
        self.assertEqual(classify("wechat", ""), "messaging")
        self.assertEqual(classify("qqmusic", ""), "music")
        self.assertEqual(classify("bilibili", ""), "video")


if __name__ == "__main__":
    unittest.main()
