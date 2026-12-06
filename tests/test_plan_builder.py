from __future__ import annotations

import unittest

from aif.surfaces.action_grammar import parse_intent
from aif.surfaces.apps import app_profile, resolve_app
from aif.surfaces.plan_builder import build_plan


class PlanBuilderTests(unittest.TestCase):
    def build(self, text, window):
        identity = resolve_app(window)
        intent = parse_intent(text, app_name=identity.name,
                              app_category=identity.category)
        return identity, intent, build_plan(intent, identity) if intent else None

    def test_game_howto_builds_two_step_dataflow_plan(self):
        identity, intent, plan = self.build(
            "王者怎么玩", {"app_id": "com.tencent.tmgp.sgame", "title": "王者荣耀"})
        self.assertEqual(intent.verb, "howto")
        self.assertEqual([step.capability for step in plan.steps],
                         ["web_search", "open_url"])
        self.assertEqual(plan.steps[1].depends_on, ["search"])
        self.assertEqual(plan.steps[1].arguments["url"], "{search.0.url}")
        self.assertEqual(plan.meta["verb"], "howto")

    def test_howto_outside_game_still_builds_web_plan(self):
        identity = resolve_app({"app_id": "ai.opencode.desktop", "title": "OpenCode"})
        intent = parse_intent("王者怎么玩", app_name=identity.name,
                              app_category=identity.category)
        plan = build_plan(intent, identity)
        self.assertIsNotNone(plan)
        self.assertEqual([step.capability for step in plan.steps],
                         ["web_search", "open_url"])

    def test_open_intent_uses_app_task(self):
        _, _, plan = self.build("打开QQ音乐", {"app_id": "qqmusic", "title": ""})
        self.assertEqual([step.capability for step in plan.steps], ["app_task"])

    def test_screenshot_uses_capture_tool(self):
        _, _, plan = self.build("截图", {"app_id": "qqmusic", "title": ""})
        self.assertEqual(plan.steps[0].capability, "capture_screen")

    def test_document_annotate_plan(self):
        _, _, plan = self.build("总结当前页面", {"app_id": "wps", "title": "周报.docx"})
        self.assertEqual(plan.steps[0].capability, "annotate_document")

    def test_game_annotate_is_rejected(self):
        _, _, plan = self.build("总结当前页面",
                                {"app_id": "com.tencent.tmgp.sgame", "title": ""})
        self.assertIsNone(plan)

    def test_profile_limits_tools_and_sets_tone(self):
        identity = resolve_app({"app_id": "com.tencent.tmgp.sgame", "title": ""})
        profile = app_profile(identity)
        self.assertIn("app_task", profile["tools"])
        self.assertEqual(profile["observation"], "a11y")
        self.assertIn("tone", profile)


if __name__ == "__main__":
    unittest.main()
