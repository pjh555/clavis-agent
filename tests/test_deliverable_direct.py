from __future__ import annotations

import unittest

from aif.cognitive.deliverable import (
    android_inventory_answer, direct_answer, evidence_digest, summary_only,
)


class _Source:
    def __init__(self, capability: str, result):
        self.capability = capability
        self.result = result


class DirectAnswerTests(unittest.TestCase):
    def test_android_activity_is_rendered(self):
        source = _Source(
            "android_current_activity",
            "topResumedActivity=ActivityRecord{1 u0 "
            "com.android.droidloom.home/.HomeActivity t2}")
        answer = direct_answer("查看安卓当前应用", source)
        self.assertIn("com.android.droidloom.home", answer)
        self.assertIn("HomeActivity", answer)

    def test_web_search_is_rendered_for_search_goal(self):
        source = _Source("web_search", [
            {"title": "Clavis Agent", "url": "https://example.com",
             "snippet": "Desktop agent"},
        ])
        answer = direct_answer("搜索 Clavis Agent", source)
        self.assertIn("Clavis Agent", answer)
        self.assertIn("https://example.com", answer)

    def test_web_search_synthesis_goal_keeps_model_path(self):
        source = _Source("web_search", [{"title": "Clavis Agent"}])
        self.assertEqual(direct_answer("总结 Clavis Agent 的资料", source), "")

    def test_evidence_digest_renders_multiple_sources(self):
        class Source:
            def __init__(self, capability, result):
                self.capability = capability
                self.result = result
        digest = evidence_digest("汇总工具结果", {
            "clip": Source("get_clipboard", {"text": "hello"}),
            "windows": Source("list_windows", [{"title": "OpenCode"}]),
        })
        self.assertIn("[get_clipboard] hello", digest)
        self.assertIn("OpenCode", digest)

    def test_android_inventory_membership(self):
        class Source:
            def __init__(self, capability, result):
                self.capability = capability
                self.result = result
        answer = android_inventory_answer(
            "查看安卓当前应用，然后列出已安装应用，判断是否在列表里",
            {
                "activity": Source(
                    "android_current_activity",
                    "topResumedActivity=ActivityRecord{1 u0 "
                    "com.android.droidloom.home/.HomeActivity t2}"),
                "apps": Source("android_list_apps", [
                    {"name": "Home", "package": "com.android.droidloom"}])
            })
        self.assertIn("当前前台应用：com.android.droidloom.home", answer)
        self.assertIn("是否在已安装应用列表中：是", answer)

    def test_summary_only_detection(self):
        self.assertTrue(summary_only("只汇总工具结果"))
        self.assertTrue(summary_only("汇总当前桌面上下文"))
        self.assertFalse(summary_only("分析搜索结果的差异"))
        self.assertFalse(summary_only("判断前台应用是否在列表里"))

    def test_translate_and_read_url_use_text(self):
        self.assertEqual(direct_answer(
            "翻译 hello", _Source("translate_text", {"text": "你好"})), "你好")
        self.assertIn("Example Domain", direct_answer(
            "阅读 https://example.com",
            _Source("read_url", {"text": "Example Domain"})))


if __name__ == "__main__":
    unittest.main()
