"""The desktop task loop must never replay unacknowledged input."""
from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

from aif.platform import android_operator as legacy


class DesktopOperatorTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch("aif.desktop.operator.time.sleep"))
        self.vision = self.enterContext(patch.object(legacy, "_vision_plan", return_value=None))
        self.config = {"computer_control": {"allow_windows": True}}
        self.app = {"id": "org.example.Editor.desktop", "name": "Editor"}
        self.window = {"id": 18, "title": "Editor", "app_id": "org.example.Editor"}
        self.observation = {"ok": True, "window": self.window, "ocr_text": "Editor",
                            "geometry": {"x": -20, "y": 50, "width": 800, "height": 600}}
        self.svc = SimpleNamespace(
            execute_tool=Mock(return_value={"ok": True}),
            desktop_app_for=Mock(return_value=self.app),
            find_installed_app=Mock(return_value=self.app),
            desktop_window_for=Mock(return_value=self.window),
            desktop_focus_is_app=Mock(return_value=True),
            desktop_message_flow=Mock(return_value=None),
            desktop_observe=Mock(return_value=self.observation),
            desktop_semantic_plan=Mock(return_value={"action": "done"}),
            desktop_goal_verified=Mock(return_value=False),
            desktop_type_text=Mock(return_value={"ok": True}),
            desktop_click=Mock(return_value={"ok": True}),
            send_key=Mock(return_value={"ok": True}))

    def task(self, goal="在 Editor 中输入文本", **options):
        return legacy._desktop_app_task(self.svc, self.config, goal, **options)

    def test_open_existing_window_uses_focus_tool_only(self):
        result = self.task("打开 Editor")
        self.assertTrue(result["ok"])
        self.svc.execute_tool.assert_called_once_with("focus_window", {"id": 18}, self.config)
        self.svc.desktop_observe.assert_not_called()
        self.svc.desktop_message_flow.assert_not_called()

    def test_launch_by_full_id_and_focus_after_window_appears(self):
        self.svc.desktop_window_for.side_effect = [None, None, self.window]
        result = self.task("启动 org.example.Editor.desktop")
        self.assertTrue(result["ok"])
        self.assertEqual(self.svc.execute_tool.call_args_list, [
            call("open_app", {"app_id": self.app["id"]}, self.config),
            call("focus_window", {"id": 18}, self.config)])
        self.assertEqual([s["action"] for s in result["steps"]], ["launch", "focus"])

    def test_missing_or_partial_target_never_uses_fuzzy_catalog(self):
        self.assertFalse(self.task("打开 EditorX")["ok"])
        self.assertFalse(self.task("打开 Editor Pro")["ok"])
        self.svc.desktop_app_for.return_value = None
        self.assertFalse(self.task("打开 Ed")["ok"])
        self.assertFalse(self.task("在 Missing 中输入内容")["ok"])
        self.svc.find_installed_app.assert_not_called()
        self.svc.execute_tool.assert_not_called()
        self.svc.desktop_observe.assert_not_called()

    def test_name_with_spaces_and_followup_action(self):
        self.app["name"] = "Editor Pro"
        self.assertTrue(self.task("打开 Editor Pro 并查看内容")["ok"])
        self.svc.desktop_semantic_plan.assert_called_once()

    def test_launch_and_focus_failures_stop_before_input(self):
        self.svc.execute_tool.return_value = {"ok": False, "error": "denied"}
        for window in (None, self.window):
            self.svc.desktop_window_for.return_value = window
            result = self.task()
            self.assertFalse(result["ok"])
            self.assertEqual(result["error"], "denied")
        self.assertEqual(self.svc.execute_tool.call_count, 2)
        self.svc.execute_tool.return_value = {"ok": True}
        self.svc.desktop_window_for.return_value = None
        self.assertFalse(self.task()["ok"])
        self.assertEqual(self.svc.execute_tool.call_count, 3)
        self.svc.desktop_observe.assert_not_called()
        self.svc.desktop_message_flow.assert_not_called()

    def test_focus_acknowledgement_is_not_focus_verification(self):
        self.svc.desktop_focus_is_app.return_value = False
        self.assertFalse(self.task("打开 Editor")["ok"])
        self.svc.desktop_message_flow.assert_not_called()

    def test_planner_delay_loses_focus_before_input(self):
        def plan(*args):
            self.svc.desktop_focus_is_app.return_value = False
            return {"action": "type", "text": "some text"}

        self.svc.desktop_semantic_plan.side_effect = plan
        self.assertFalse(self.task()["ok"])
        self.svc.desktop_type_text.assert_not_called()
        self.svc.desktop_semantic_plan.assert_called_once()

    def test_other_window_in_same_app_stops_planning(self):
        self.observation["window"] = {**self.window, "id": 19}
        self.assertFalse(self.task()["ok"])
        self.svc.desktop_semantic_plan.assert_not_called()

    def test_typing_failure_never_submits_browser_search(self):
        self.app.update(id="firefox.desktop", name="Firefox")
        self.svc.desktop_type_text.return_value = {"ok": False, "error": "input failed"}
        result = self.task("打开 Firefox 搜索 Linux")
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"], "input failed")
        self.svc.send_key.assert_called_once_with(self.config, "l", ("ctrl",))
        self.svc.desktop_type_text.assert_called_once()
        self.svc.desktop_semantic_plan.assert_not_called()

    def test_failed_browser_shortcut_never_types(self):
        self.app.update(id="firefox.desktop", name="Firefox")
        self.svc.send_key.return_value = {"ok": False}
        self.assertFalse(self.task("打开 Firefox 搜索 Linux")["ok"])
        self.svc.desktop_type_text.assert_not_called()
        self.svc.send_key.assert_called_once()

    def test_click_failure_or_timeout_does_not_retry_or_continue(self):
        self.svc.desktop_semantic_plan.return_value = {"action": "click", "x": 15, "y": 24}
        self.svc.desktop_click.side_effect = [{"ok": False, "error": "failed"}, TimeoutError()]
        for _ in range(2):
            self.assertFalse(self.task(max_steps=8)["ok"])
        self.assertEqual(self.svc.desktop_click.call_args_list, [call(self.config, -5, 74)] * 2)
        self.assertEqual(self.svc.desktop_semantic_plan.call_count, 2)
        self.svc.desktop_goal_verified.assert_not_called()

    def test_click_outside_capture_is_refused(self):
        self.svc.desktop_semantic_plan.return_value = {"action": "click", "x": 800, "y": 0}
        result = self.task()
        self.assertFalse(result["ok"])
        self.assertIn("坐标", result["error"])
        self.svc.desktop_click.assert_not_called()

    def test_vision_step_observes_and_verifies_without_replay(self):
        self.observation["ocr_text"] = ""
        self.vision.return_value = {"action": "key", "key": "Tab"}
        self.svc.desktop_goal_verified.return_value = True
        result = self.task()
        self.assertTrue(result["ok"])
        self.assertEqual(self.vision.call_args.kwargs["backend"], "desktop")
        self.svc.send_key.assert_called_once_with(self.config, "Tab", ())
        self.assertEqual(self.svc.desktop_observe.call_count, 2)
        self.svc.desktop_semantic_plan.assert_not_called()

    def test_message_failure_is_final(self):
        self.svc.desktop_message_flow.return_value = {"ok": False, "error": "contact missing"}
        result = self.task(confirm=True)
        self.assertFalse(result["ok"])
        self.svc.desktop_observe.assert_not_called()
        self.svc.desktop_type_text.assert_not_called()

    def test_delegate_preserves_confirmation_and_limit(self):
        self.app.update(id="droidloom-demo.desktop", name="Demo")
        with patch.object(legacy, "_android_app_task", return_value={"ok": True}) as mobile:
            result = self.task("打开 Demo", max_steps=3, confirm=True)
        self.assertTrue(result["ok"])
        mobile.assert_called_once_with(self.svc, self.config, "打开 Demo", max_steps=3, confirm=True)
        self.svc.execute_tool.assert_not_called()
