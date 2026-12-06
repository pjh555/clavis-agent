from __future__ import annotations

import json
import re
import tempfile
import threading
import unittest
from dataclasses import fields, replace
from pathlib import Path
from unittest.mock import patch

import cv2
import numpy as np

from aif.platform import android_operator as op
from aif.platform.android_operator import AndroidOperatorServices
from aif.calibration import ConfidenceCalibrator
from aif.ui_state import UiStateTracker
from aif.capability import CapabilityRegistry
from aif.control_flow import ControlSessionStore
from aif.control_memory import ControlMemory
from aif.operations import OperationJournal
from aif.preferences import PreferenceStore


def services(**overrides) -> AndroidOperatorServices:
    values = {}
    for item in fields(AndroidOperatorServices):
        name = item.name
        if name == "state_dir":
            values[name] = Path(tempfile.gettempdir())
        elif name == "app_risk_words":
            values[name] = re.compile(r"发送|支付|delete", re.I)
        elif name == "load_config":
            values[name] = lambda: {}
        elif name == "android_apps":
            values[name] = lambda: []
        elif name == "mobile_screen_size":
            values[name] = lambda config, device: (1080, 2400)
        elif name == "clean_ocr_text":
            values[name] = lambda text: text
        elif name == "prepare_ocr_image":
            values[name] = lambda path, max_dim=1280: (path, 1, 1)
        elif name in ("desktop_observe", "vision_plan", "desktop_semantic_plan"):
            values[name] = lambda *args, **kwargs: {}
        elif name in ("deepseek_ocr",):
            values[name] = lambda *args, **kwargs: ("", 0)
        elif name in ("deepseek_ready", "vision_reachable", "goal_wants_result",
                      "simple_open_goal", "observation_contains"):
            values[name] = lambda *args, **kwargs: False
        elif name in ("android_serial", "mobile_device"):
            values[name] = lambda config: ""
        elif name in ("node_click_point", "desktop_app_for",
                      "desktop_window_for"):
            values[name] = lambda *args, **kwargs: None
        elif name in ("find_installed_app", "goal_query", "goal_target",
                      "node_label"):
            values[name] = lambda *args, **kwargs: ""
        else:
            values[name] = lambda *args, **kwargs: {"ok": True, "output": {}}
    values.update(overrides)
    return AndroidOperatorServices(**values)


class AndroidOperatorTests(unittest.TestCase):
    def execution_services(self, mcp, *, foreground="com.demo/.Main"):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        directory = Path(temp.name)
        self.adb_inputs = []
        self.mcp_inputs = []
        self.foreground = foreground
        self.controls = [{"ref": str(n), "text": f"control {n}", "type": "Button",
                          "coordinates": {"x": n, "y": n, "width": 50, "height": 50}}
                         for n in range(15)]
        self.journal = OperationJournal(directory / "aif.sqlite3")

        def adb(config, args):
            self.assertEqual(config["computer_control"]["adb_serial"], "device")
            if args[:2] == ["shell", "input"]:
                self.adb_inputs.append(args)
            if args[:3] == ["shell", "dumpsys", "package"]:
                return {"ok": True, "output": "  versionName=test-v1"}
            return {"ok": True, "output": f"topResumedActivity: {self.foreground}"}

        def call(config, name, args):
            self.assertEqual(args.get("device"), "device")
            if name == "mobile_get_foreground_app":
                return {"ok": True, "output": self.foreground}
            if name == "mobile_get_screen_size":
                return {"ok": True, "output": "1080 x 1920"}
            if name == "mobile_list_elements_on_screen":
                return {"ok": True, "output": json.dumps(self.controls)}
            self.mcp_inputs.append(name)
            record = self.journal.get(f"parent:android:{len(self.mcp_inputs)}")
            self.assertIsNotNone(record)
            self.assertEqual(record.status, "running")
            self.assertEqual(record.arguments_hash, self.journal.arguments_hash({
                "device": "device", "foreground": list(op._activity(self.foreground)),
                "controls": op._controls_digest({"ok": True, "output": json.dumps(self.controls)}),
                "payload_hash": self.journal.arguments_hash(args),
            }))
            return mcp(name)

        return services(state_dir=directory, adb=adb, mcp_call_tool=call,
                        android_serial=lambda _: "device",
                        mcp_full_name=lambda _, tool: tool,
                        android_apps=lambda: [{"name": "Demo", "package": "com.demo"}])

    def execute(self, svc, goal, cancel=None):
        config = {"computer_control": {"enabled": True, "adb_serial": "device"}}
        registry = CapabilityRegistry(operations=self.journal)
        registry.sync_tool_specs([{"function": {"name": "app_task"}}],
                                 lambda name, args, sid: op._app_task(
                                     svc, config, goal, backend="android"))
        return registry.execute("app_task", operation_id="parent",
                                cancelled=cancel.is_set if cancel else None)

    def test_missing_mcp_receipt_aborts_before_adb_fallback(self):
        svc = self.execution_services(lambda _: {"ok": False, "error": "timeout",
                                                  "uncertain": True})
        with patch.object(op, "_mobile_semantic_plan",
                          return_value={"action": "tap", "target_ref": "1"}):
            result = self.execute(svc, "处理 Demo")
        self.assertFalse(result.ok)
        self.assertTrue(result.meta["uncertain"])
        self.assertEqual(result.error, "timeout")
        self.assertEqual(self.mcp_inputs, ["mobile_click_on_screen_at_coordinates"])
        self.assertEqual(self.adb_inputs, [])
        self.assertEqual(self.journal.get("parent:android:1").status, "uncertain")

    def test_launch_acknowledgment_without_target_package_is_not_success(self):
        svc = self.execution_services(lambda _: {"ok": True},
                                      foreground="com.demo.other/.Main")
        with patch.object(op.time, "sleep"):
            result = self.execute(svc, "打开 Demo")
        self.assertFalse(result.ok)
        self.assertTrue(result.meta["uncertain"])
        self.assertIn("可核验回执", result.error)
        self.assertEqual(self.mcp_inputs, ["mobile_launch_app"])
        self.assertEqual(self.journal.get("parent:android:1").status, "uncertain")

    def test_cancellation_stops_next_input_after_first_receipt(self):
        cancel = threading.Event()

        def mcp(name):
            cancel.set()
            return {"ok": True}

        svc = self.execution_services(mcp)
        with patch.object(op, "_mobile_semantic_plan",
                          return_value={"action": "tap", "target_ref": "1"}), \
                patch.object(op.time, "sleep"):
            result = self.execute(svc, "处理 Demo", cancel)
        self.assertFalse(result.ok)
        self.assertTrue(result.output["cancelled"])
        self.assertEqual(self.mcp_inputs, ["mobile_click_on_screen_at_coordinates"])
        self.assertEqual(self.adb_inputs, [])
        self.assertEqual(self.journal.get("parent:android:1").status, "done")

    def test_fallback_is_blocked_when_adb_serial_is_not_the_observed_device(self):
        svc = self.execution_services(lambda _: {"ok": False, "error": "unsupported",
                                                  "not_dispatched": True})
        svc = replace(svc, android_serial=lambda _: "another-device")
        with patch.object(op, "_mobile_semantic_plan",
                          return_value={"action": "tap", "target_ref": "1"}):
            result = self.execute(svc, "处理 Demo")
        self.assertFalse(result.ok)
        self.assertIn("ADB", result.error)
        self.assertEqual(self.mcp_inputs, ["mobile_click_on_screen_at_coordinates"])
        self.assertEqual(self.adb_inputs, [])

    def test_moved_control_on_same_activity_blocks_stale_click(self):
        svc = self.execution_services(lambda _: {"ok": True})

        def plan(*_):
            self.controls[1]["coordinates"]["x"] += 40
            return {"action": "tap", "target_ref": "1"}

        with patch.object(op, "_mobile_semantic_plan", side_effect=plan):
            result = self.execute(svc, "处理 Demo")
        self.assertFalse(result.ok)
        self.assertIn("控件布局已改变", result.error)
        self.assertEqual(self.mcp_inputs, [])
        self.assertEqual(self.adb_inputs, [])

    def test_navigation_profile_requires_destination_after_click(self):
        for arrive in (True, False):
            with self.subTest(arrive=arrive):
                def mcp(_):
                    if arrive:
                        self.foreground = "com.android.settings/.BatteryActivity"
                        self.controls[0]["text"] = "Battery usage"
                    return {"ok": True}

                svc = self.execution_services(mcp, foreground="com.android.settings/.Settings")
                self.controls[0].update(text="Battery", identifier="android:id/title")
                (svc.state_dir / "android-navigation.json").write_text(json.dumps({
                    "schema": 1, "device": "device", "version": "test-v1",
                    "package": "com.android.settings", "screen": [1080, 1920],
                    "before_activity": "com.android.settings.Settings",
                    "after_activity": "com.android.settings.BatteryActivity",
                }), encoding="utf-8")
                with patch.object(op.time, "sleep"), patch.object(op, "_mobile_semantic_plan") as planner:
                    result = self.execute(svc, "查看电池用量")
                self.assertEqual(result.ok, arrive)
                planner.assert_not_called()
                self.assertEqual(self.mcp_inputs, ["mobile_click_on_screen_at_coordinates"])
                if arrive:
                    self.assertEqual(result.output["navigation"], "settings_battery_usage")
                else:
                    self.assertTrue(result.meta["uncertain"])

    def test_find_node_matches_text_description_or_id(self):
        node = op._android_find_node(services(), [
            {"text": "", "description": "", "resource_id": "com.demo:id/search",
             "center": [100, 200]},
        ], "search")
        self.assertEqual(node["resource_id"], "com.demo:id/search")

    def test_risky_goal_requires_confirmation(self):
        result = op._app_task(
            services(), {"computer_control": {"enabled": True}},
            "发送消息给小明", backend="desktop")
        self.assertFalse(result["ok"])
        self.assertTrue(result["requires_confirmation"])

    def test_foreground_uses_injected_tool_and_cache(self):
        calls = []

        def execute_tool(name, arguments, config):
            calls.append(name)
            return {"ok": True, "output": "mResumedActivity: com.demo/.Main"}

        svc = services(execute_tool=execute_tool)
        first = op._android_foreground(svc)
        second = op._android_foreground(svc)
        self.assertEqual(first["package"], "com.demo")
        self.assertEqual(first, second)
        self.assertEqual(calls, ["android_current_activity"])

    def test_control_task_closes_blocker_then_starts(self):
        with tempfile.TemporaryDirectory() as temp:
            state = Path(temp) / "aif.sqlite3"
            taps = []

            def adb(config, args):
                if args[:2] == ["shell", "input"] and args[2] == "tap":
                    taps.append(args[3] + "," + args[4])
                return {"ok": True}

            ctx1 = op.ControlContext(
                app="game", activity="game/.Main", ocr_text="公告",
                elements=(op.GroundedElement(
                    "x", "button", "X", (0, 0, 10, 10), (50, 50),
                    0.9, "ocr", True),))
            ctx2 = op.ControlContext(
                app="game", activity="game/.Main", ocr_text="大厅 开始游戏",
                elements=(op.GroundedElement(
                    "start", "button", "开始游戏", (0, 0, 10, 10), (150, 150),
                    0.9, "ocr", True),))
            ctx3 = op.ControlContext(
                app="game", activity="game/.Loading", ocr_text="加载中")
            svc = services(
                adb=adb,
                control_sessions=ControlSessionStore(state),
                control_memory=ControlMemory(state),
                preferences=PreferenceStore(state),
                calibrator=ConfidenceCalibrator())
            observation = {"ok": True, "screen": [300, 600],
                           "foreground": "game/.Main", "ocr_text": "公告"}
            with patch.object(op, "_android_control_context",
                              side_effect=[ctx1, ctx2, ctx3]), \
                    patch.object(op, "_android_text_after",
                                 side_effect=["大厅", "游戏加载中", "游戏加载中"]), \
                    patch.object(op, "_mobile_observe", return_value=observation):
                result = op._android_control_task(
                    svc, {}, "device", "开始游戏", observation)
            self.assertTrue(result["ok"])
            self.assertEqual(len(result["steps"]), 2)
            self.assertEqual(taps, ["50,50", "150,150"])
            self.assertTrue(result["session_id"])

    def test_fast_control_avoids_ocr(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            state = root / "aif.sqlite3"
            before = np.zeros((200, 300, 3), dtype=np.uint8)
            cv2.line(before, (260, 20), (290, 50), (255, 255, 255), 5)
            cv2.line(before, (290, 20), (260, 50), (255, 255, 255), 5)
            after = np.zeros((200, 300, 3), dtype=np.uint8)
            before_path = root / "before.png"
            after_path = root / "after.png"
            cv2.imwrite(str(before_path), before)
            cv2.imwrite(str(after_path), after)
            taps = []

            def adb(config, args):
                if args[:2] == ["shell", "input"] and args[2] == "tap":
                    taps.append(args[3] + "," + args[4])
                return {"ok": True}

            ctx1 = op.ControlContext(
                app="game", activity="game/.Main", ocr_text="",
                screenshot=str(before_path),
                elements=(op.GroundedElement(
                    "x", "icon", "X", (0, 0, 10, 10), (275, 35),
                    0.96, "cv", True),))
            ctx2 = op.ControlContext(
                app="game", activity="game/.Main", ocr_text="",
                screenshot=str(after_path))
            svc = services(
                adb=adb,
                control_sessions=ControlSessionStore(state),
                control_memory=ControlMemory(state),
                preferences=PreferenceStore(state),
                calibrator=ConfidenceCalibrator())
            observation = {"ok": True, "screen": [300, 200],
                           "foreground": "game/.Main", "ocr_text": "",
                           "screenshot": str(before_path)}
            with patch.object(op, "_android_control_context",
                              side_effect=[ctx1, ctx2, ctx2]), \
                    patch.object(op, "_android_fast_after",
                                 return_value=ctx2), \
                    patch.object(op, "_android_text_after",
                                 side_effect=AssertionError("OCR called")):
                result = op._android_control_task(
                    svc, {}, "device", "关闭公告", observation, fast=True)
            self.assertTrue(result["ok"])
            self.assertEqual(taps, ["275,35"])

    def test_start_that_opens_blocker_requires_confirmation(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            before = np.zeros((200, 300, 3), dtype=np.uint8)
            after = before.copy()
            after[80:120, 120:180] = 255
            before_path = root / "before.png"
            after_path = root / "after.png"
            cv2.imwrite(str(before_path), before)
            cv2.imwrite(str(after_path), after)
            taps = []

            def adb(config, args):
                if args[:2] == ["shell", "input"] and args[2] == "tap":
                    taps.append(args[3] + "," + args[4])
                return {"ok": True}

            ctx1 = op.ControlContext(
                app="game", activity="game/.Main", ocr_text="大厅 开始游戏",
                screenshot=str(before_path),
                elements=(op.GroundedElement(
                    "start", "button", "开始游戏", (0, 0, 10, 10), (150, 150),
                    0.9, "ocr", True),))
            ctx2 = op.ControlContext(
                app="game", activity="game/.Main", ocr_text="取消 确定",
                screenshot=str(after_path),
                elements=(op.GroundedElement(
                    "cancel", "button", "取消", (0, 0, 10, 10), (120, 100),
                    0.9, "ocr", True),))
            svc = services(
                adb=adb,
                control_sessions=ControlSessionStore(root / "aif.sqlite3"),
                control_memory=ControlMemory(root / "aif.sqlite3"),
                preferences=PreferenceStore(root / "aif.sqlite3"),
                calibrator=ConfidenceCalibrator())
            observation = {"ok": True, "screen": [300, 200],
                           "foreground": "game/.Main", "ocr_text": "",
                           "screenshot": str(before_path)}
            with patch.object(op, "_android_control_context",
                              side_effect=[ctx1, ctx2, ctx2]), \
                    patch.object(op, "_android_fast_after",
                                 return_value=ctx2), \
                    patch.object(op, "_android_fast_observe",
                                 return_value={"ok": True, "screen": [300, 200],
                                               "foreground": "game/.Main",
                                               "ocr_text": "",
                                               "screenshot": str(after_path)}):
                result = op._android_control_task(
                    svc, {}, "device", "开始游戏", observation,
                    max_steps=3, fast=True)
            self.assertFalse(result["ok"])
            self.assertEqual(result["status"], "approval")
            self.assertTrue(result["requires_confirmation"])
            self.assertEqual(taps, ["150,150"])

    def test_control_context_carries_page_state(self):
        svc = services(ui_tracker=UiStateTracker())
        observation = {"app": "game", "foreground": "game/.Main",
                       "ocr_text": "大厅", "nodes": [], "screen": [300, 600]}
        context = op._android_control_context(svc, {}, "device", "开始游戏",
                                              observation)
        self.assertTrue(context.page_key.startswith("page_"))
        self.assertEqual(context.state_id, context.page_key)

    def test_scroll_action_uses_swipe_gesture(self):
        calls = []

        def adb(config, args):
            calls.append(list(args))
            if args[:3] == ["shell", "wm", "size"]:
                return {"ok": True, "output": "Physical size: 1080x2400"}
            return {"ok": True}

        svc = services(adb=adb)
        directive = op.ControlDirective(
            "scroll", "滑动查找", "scroll", "",
            {"direction": "up", "duration": 300}, {"screen_changed": True}, 0.8)
        result = op._android_control_action(svc, {}, directive)
        self.assertTrue(result["ok"])
        self.assertEqual(calls[-1][:3], ["shell", "input", "swipe"])
        self.assertEqual(calls[-1][-1], "300")

    def test_ambiguous_target_returns_clarification(self):
        context = op.ControlContext(
            app="game", activity="game/.Main", ocr_text="大厅",
            elements=(
                op.GroundedElement("a", "button", "开始游戏", (0, 0, 10, 10),
                                   (100, 200), 0.9, "ocr", True),
                op.GroundedElement("b", "button", "开始游戏", (0, 0, 10, 10),
                                   (100, 500), 0.9, "ocr", True)))
        observation = {"ok": True, "screen": [300, 600],
                       "foreground": "game/.Main", "ocr_text": "大厅"}
        svc = services()
        with patch.object(op, "_android_control_context", return_value=context):
            result = op._android_control_task(
                svc, {}, "device", "开始游戏", observation, max_steps=2, fast=True)
        self.assertFalse(result["ok"])
        self.assertEqual(result["status"], "clarification")
        self.assertEqual(result["candidates"], ["开始游戏", "开始游戏"])

    def test_desktop_url_goal_routes_to_open_url(self):
        calls = []

        def execute(name, arguments, config):
            calls.append((name, arguments.get("url")))
            return {"ok": True, "output": {}}

        result = op._desktop_app_task(
            services(execute_tool=execute), {}, "打开 https://example.com", max_steps=1)
        self.assertTrue(result["ok"])
        self.assertEqual(calls, [("open_url", "https://example.com")])

    def test_ocr_timeout_is_bounded(self):
        self.assertEqual(op._android_ocr_timeout(
            {"computer_control": {"ocr_timeout": 12}}), 12)
        self.assertEqual(op._android_ocr_timeout({}), 20)
        self.assertEqual(op._android_ocr_timeout(
            {"computer_control": {"ocr_timeout": 999}}), 60)

    def test_screenshot_requires_a_device(self):
        result = op._android_screenshot(
            services(android_serial=lambda config: ""), {})
        self.assertFalse(result["ok"])
        self.assertIn("ADB", result["error"])


if __name__ == "__main__":
    unittest.main()
