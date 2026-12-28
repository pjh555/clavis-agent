"""Desktop integration contracts with stubbed processes and no live session."""
from __future__ import annotations

import json
import subprocess
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

from aif.capability import CapabilityRegistry, PermissionPolicy, RiskLevel
from aif.desktop.selection import read_focused_text
from aif.desktop.system import SYSTEM_TOOLS
from aif.desktop.tools import ACTION, DESKTOP_TOOLS, TREE
from aif.platform.linux import LinuxWaylandPlatform
from aif.platform_tools import execute_tool, tool_error
from aif.resources import capability_resources
from aif.terminal.platform_bridge import PlatformToolBridge
from aif.tool_catalog import tool_specs


def completed(stdout="", code=0, stderr=""):
    return subprocess.CompletedProcess([], code, stdout, stderr)


class WaylandTests(unittest.TestCase):
    def setUp(self):
        self.platform = LinuxWaylandPlatform(niri="/bin/test-niri", pactl="test-pactl",
                                             wl_copy="copy", wl_paste="paste",
                                             gtk_launch="launch", wtype="keyboard")
        self.bridge = PlatformToolBridge(self.platform)
        self.run = Mock(return_value=completed())
        self.platform._run = self.run

    @patch("aif.platform.linux.graphical_env")
    def test_session_detection(self, env):
        env.return_value = {"XDG_CURRENT_DESKTOP": "KDE", "WAYLAND_DISPLAY": "wayland-1"}
        self.assertEqual(self.platform.environment()["compositor"], "")
        env.return_value["NIRI_SOCKET"] = "/tmp/fixture.sock"
        self.assertEqual(self.platform.environment()["compositor"], "niri")

    def test_niri_commands(self):
        self.run.return_value = completed(json.dumps([
            {"id": 23, "title": "文档", "app_id": "writer", "workspace_id": 0, "is_focused": True}]))
        self.assertEqual(self.bridge.list_windows()["output"], [
            {"id": "23", "title": "文档", "app_id": "writer", "workspace_id": "0", "focused": True}])
        self.assertTrue(self.bridge.focus_window("23")["ok"])
        self.assertTrue(self.bridge.close_window("23")["ok"])
        self.assertEqual(self.run.call_args_list, [
            call(["/bin/test-niri", "msg", "--json", "windows"]),
            call(["/bin/test-niri", "msg", "action", "focus-window", "--id", "23"]),
            call(["/bin/test-niri", "msg", "action", "close-window", "--id", "23"]),
        ])

    def test_failed_reads_are_not_empty_results(self):
        for read in (self.bridge.list_windows, self.bridge.get_clipboard):
            self.run.side_effect = FileNotFoundError()
            self.assertIn("找不到命令", read()["error"])
            self.run.side_effect = None
            self.run.return_value = completed(code=1, stderr="no session")
            self.assertIn("no session", read()["error"])
        for invalid in ("", "{}", "not json", "[null]", "[{}]"):
            self.run.return_value = completed(invalid)
            self.assertFalse(self.bridge.list_windows()["ok"])
        self.run.return_value = completed("[]")
        self.assertEqual(self.bridge.list_windows(), {"ok": True, "output": []})
        self.run.return_value = completed("")
        self.assertEqual(self.bridge.get_clipboard(), {"ok": True, "output": ""})

    def test_failure_is_not_overridden_by_output(self):
        adapter = Mock()
        bridge = PlatformToolBridge(adapter)
        adapter.list_windows.return_value = {"ok": False, "output": [], "stderr": "no socket"}
        adapter.clipboard_get.return_value = {"ok": False, "output": "outdated"}
        adapter.close_window.return_value = {"ok": False, "output": "do not trust"}
        adapter.type_text.return_value = False
        self.assertEqual(bridge.list_windows()["error"], "no socket")
        self.assertFalse(bridge.get_clipboard()["ok"])
        self.assertFalse(bridge.close_window("23")["ok"])
        self.assertFalse(bridge.type_text("text")["ok"])
        self.assertTrue(PlatformToolBridge(object()).get_clipboard()["unsupported"])

    @patch("aif.platform.linux.graphical_env", return_value={})
    @patch("aif.platform.linux.subprocess.run")
    def test_clipboard_owner_detaches_and_text_uses_stdin(self, run, env):
        run.return_value = completed()
        platform = LinuxWaylandPlatform(wtype="keyboard", wl_copy="copy")
        text = "-k Left\n中文"
        self.assertTrue(platform.clipboard_set(text)["ok"])
        self.assertEqual(run.call_args.args[0], ["copy"])
        self.assertEqual(run.call_args.kwargs["input"], text)
        self.assertEqual(run.call_args.kwargs["stdout"], subprocess.DEVNULL)
        self.assertEqual(run.call_args.kwargs["stderr"], subprocess.DEVNULL)
        self.assertTrue(platform.type_text(text)["ok"])
        self.assertEqual(run.call_args.args[0], ["keyboard", "-"])
        self.assertEqual(run.call_args.kwargs["input"], text)
        self.assertFalse(run.call_args.kwargs.get("shell"))
        run.return_value = completed(b"line 1\r\nline 2\r\n", stderr=b"")
        self.assertEqual(platform.clipboard_get(), "line 1\r\nline 2\r\n")
        self.assertFalse(run.call_args.kwargs["text"])

    @patch("aif.platform.linux.shutil.which", return_value="/usr/bin/wl-copy")
    def test_snapshot_refuses_non_restorable_formats(self, which):
        self.run.return_value = completed("text/plain;charset=utf-8\nimage/png\n")
        with self.assertRaises(RuntimeError):
            self.platform.clipboard_snapshot()
        self.run.assert_called_once_with(["paste", "--list-types"])
        self.run.side_effect = [completed("text/plain\nUTF8_STRING\n"), completed("  original\n")]
        self.assertEqual(self.platform.clipboard_snapshot(), "  original\n")
        self.run.assert_called_with(["paste", "--no-newline", "--type", "text"])

    def test_timeout_does_not_echo_input(self):
        self.run.side_effect = subprocess.TimeoutExpired(["keyboard", "private-text"], 1)
        result = self.bridge.type_text("private-text")
        self.assertFalse(result["ok"])
        self.assertIn("超时", result["error"])
        self.assertNotIn("private-text", str(result))

    @patch("aif.platform.linux.shutil.which", return_value="/usr/bin/writer")
    def test_legacy_command_is_tokenized_without_shell(self, which):
        self.assertTrue(self.platform.open_app(command='writer "My notes.txt"')["ok"])
        self.run.assert_called_once_with(
            ["/bin/test-niri", "msg", "action", "spawn", "--", "writer", "My notes.txt"])
        self.assertFalse(self.platform.open_app(command='writer "bad')["ok"])
        self.assertTrue(self.bridge.open_app("org.writer.desktop")["ok"])
        self.run.assert_called_with(["launch", "org.writer.desktop"], detach=True)

    def test_audio_preserves_mute_volume_and_default(self):
        sinks = [{"name": "usb", "index": 5, "description": "USB", "mute": True,
                  "volume": {"front-left": {"value_percent": "36%"}}}]
        self.run.side_effect = [completed(json.dumps(sinks)), completed("usb\n"), completed()]
        sink, = self.platform.list_audio()
        self.assertEqual((sink.name, sink.volume, sink.muted, sink.default), ("usb", 36, True, True))
        self.assertTrue(self.bridge.set_audio_volume(230)["ok"])
        self.assertEqual(self.run.call_args_list, [
            call(["test-pactl", "-f", "json", "list", "sinks"]),
            call(["test-pactl", "get-default-sink"]),
            call(["test-pactl", "set-sink-volume", "@DEFAULT_SINK@", "150%"]),
        ])


class SystemToolTests(unittest.TestCase):
    def setUp(self):
        self.services = SimpleNamespace(
            error=tool_error, computer_config=lambda cfg: cfg, grounding=None,
            niri_json=Mock(), niri_action=Mock(return_value={"ok": True}),
            search_installed_apps=Mock(), platform_call=Mock(return_value=None),
            run_command=Mock(return_value={"ok": True}), audio_devices=Mock(),
            read_focused_text=Mock())

    def invoke(self, tool, args=None, **policy):
        return execute_tool(self.services, tool, args or {}, policy)

    def catalog(self, **cc):
        services = SimpleNamespace(
            computer_config=lambda _: cc, section_enabled=lambda *_: False, deepseek_ready=lambda _: False,
            discover_skills=lambda _: [], mcp_config=lambda _: {"enabled": False},
            mcp_summary=lambda _: [], session_attachments=lambda _: set())
        return {spec["function"]["name"]: spec for spec in tool_specs(services, {})}

    def test_desktop_registry_binds_all_contracts(self):
        self.assertEqual(SYSTEM_TOOLS.keys(), DESKTOP_TOOLS.keys())
        catalog = self.catalog()
        self.assertTrue(SYSTEM_TOOLS.keys() <= catalog.keys())
        registry = CapabilityRegistry()
        registry.sync_tool_specs(catalog.values(), Mock())
        self.assertFalse(registry.get(TREE).idempotent)
        self.assertFalse(registry.get(TREE).side_effect)
        for name in (ACTION, "desktop_click"):
            self.assertIs(registry.get(name).risk, RiskLevel.HIGH)
            self.assertTrue(registry.get(name).side_effect)
        for name in (TREE, ACTION, "desktop_click", "get_clipboard", "read_focused_app_text"):
            self.assertEqual(capability_resources(name), ("desktop",))
        self.assertEqual(capability_resources("set_audio_volume"), ("audio",))
        self.assertEqual(capability_resources("list_audio_devices"), ())

    def test_discovery_cannot_mutate_tree_validation(self):
        params = self.catalog()[ACTION]["function"]["parameters"]
        params["properties"]["action"]["enum"].append("unknown")
        params["required"].clear()
        result = self.invoke(ACTION, {"snapshot_id": "a", "node_id": "b", "action": "unknown"})
        self.assertEqual(result["code"], "invalid_request")
        self.assertEqual(self.invoke(ACTION, {})["code"], "invalid_request")

    def test_window_selection_requires_windows_but_focused_text_does_not(self):
        name = "read_focused_app_text"
        policy = PermissionPolicy(lambda: {"computer_control": {"allow_windows": False}})
        self.assertTrue(policy.check(name).allowed)
        self.assertFalse(policy.check(name, arguments={"window_id": 7}).allowed)
        self.assertNotIn("window_id", self.catalog(allow_windows=False)[name]["function"]["parameters"]["properties"])
        self.assertIn("window_id", self.catalog()[name]["function"]["parameters"]["properties"])

    def test_permissions_precede_io(self):
        policies = {
            "allow_input": ["desktop_move", "desktop_click", "type_text", "press_key",
                            "key_combo", "read_focused_app_text", ACTION],
            "allow_clipboard": ["set_clipboard", "get_clipboard", "read_focused_app_text"],
            "allow_audio": ["list_audio_devices", "set_default_audio_device", "set_audio_volume"],
            "allow_windows": ["list_windows", "list_monitors", "focus_window", "close_window",
                              "toggle_fullscreen", "focus_monitor", "move_window_to_monitor", TREE, ACTION],
            "allow_launch": ["list_installed_apps", "open_app", "open_url"],
        }
        for flag, names in policies.items():
            disabled = {flag: False}
            policy = PermissionPolicy(lambda: {"computer_control": disabled})
            self.assertEqual(SYSTEM_TOOLS.keys() - self.catalog(**disabled).keys(), set(names))
            for name in names:
                with self.subTest(name=name, permission=flag):
                    self.assertFalse(policy.check(name).allowed)
                    result = self.invoke(name, **disabled)
                    if name in (TREE, ACTION):
                        self.assertEqual(result["code"], "forbidden")
                    else:
                        self.assertIn("未启用", result["error"])
        self.assertFalse(self.invoke("read_focused_app_text", {"window_id": 8}, allow_windows=False)["ok"])
        for name in SYSTEM_TOOLS:
            self.assertIn("关闭", self.invoke(name, enabled=False)["error"])
        for service in vars(self.services).values():
            if isinstance(service, Mock):
                service.assert_not_called()

    def test_launch_requires_exact_unambiguous_installed_application(self):
        self.services.search_installed_apps.return_value = [
            {"id": "notes.desktop", "name": "Notes", "command": "unused"},
            {"id": "other.desktop", "name": "Notes"}]
        for args in ({"app_id": "Note"}, {"app_id": "Notes"},
                     {"app_id": "notes.desktop", "command": "unused"}):
            self.assertFalse(self.invoke("open_app", args)["ok"])
        self.services.platform_call.assert_not_called()
        self.assertTrue(self.invoke("open_app", {"app_id": "notes.desktop"})["ok"])
        self.services.platform_call.assert_called_once_with("open_app", "notes.desktop")
        self.services.run_command.assert_called_once_with(["gtk-launch", "notes.desktop"], {})

    def test_no_retry_after_platform_failure(self):
        failure = {"ok": False, "error": "timeout"}
        self.services.platform_call.return_value = failure
        for name, args in (("type_text", {"text": "a"}), ("focus_window", {"id": 2}),
                           ("set_clipboard", {"text": ""}), ("open_url", {"url": "https://example.org"})):
            self.assertEqual(self.invoke(name, args), failure)
        self.services.niri_action.assert_not_called()
        self.services.run_command.assert_not_called()

    def test_monitors_use_mode_index_and_focused_output(self):
        self.services.niri_json.side_effect = [
            {"ok": True, "output": json.dumps({
                "eDP-1": {"current_mode": 0, "modes": [{"width": 1920, "height": 1080}]},
                "DP-1": {"logical": {"width": 1440, "height": 900}}})},
            {"ok": True, "output": '{"name":"DP-1"}'},
        ]
        self.assertEqual(self.invoke("list_monitors")["output"], [
            {"name": "eDP-1", "width": 1920, "height": 1080, "focused": False},
            {"name": "DP-1", "width": 1440, "height": 900, "focused": True}])
        self.assertEqual(self.services.niri_json.call_args_list,
                         [call(["outputs"], {}), call(["focused-output"], {})])

    def test_invalid_window_ids_and_malformed_json_fail(self):
        self.services.niri_json.return_value = {"ok": True, "output": "invalid"}
        for tool in ("list_monitors", "list_windows"):
            self.assertFalse(self.invoke(tool)["ok"])
        for value in ("", -1, 1.2, True, 2**64):
            self.assertFalse(self.invoke("close_window", {"id": value})["ok"])
        self.services.niri_action.assert_not_called()
        self.assertTrue(self.invoke("toggle_fullscreen", {"id": "12"})["ok"])
        self.services.niri_action.assert_called_once_with(["fullscreen-window", "--id", "12"], {})

    def test_shortcuts_preserve_xkb_names(self):
        self.assertFalse(self.invoke("key_combo", {"keys": ["ctrl", "a", "b"]})["ok"])
        self.assertTrue(self.invoke("key_combo", {"keys": ["Super", "shift", "Return"]})["ok"])
        self.services.run_command.assert_called_once_with(
            ["wtype", "-M", "logo", "-M", "shift", "-k", "Return", "-m", "shift", "-m", "logo"], {})

    def test_pointer_failure_prevents_click(self):
        self.assertFalse(self.invoke("desktop_click", {"x": 3, "y": 4, "button": "unknown"})["ok"])
        self.services.run_command.assert_not_called()
        self.services.run_command.return_value = {"ok": False, "error": "ydotoold absent"}
        self.assertFalse(self.invoke("desktop_click", {"x": 3, "y": 4})["ok"])
        self.services.run_command.assert_called_once_with(["ydotool", "mousemove", "--absolute", "3", "4"], {})

    def test_audio_fallback_and_missing_tool(self):
        self.assertTrue(self.invoke("set_audio_volume", {"percent": -1})["ok"])
        self.services.run_command.assert_called_once_with(
            ["pactl", "set-sink-volume", "@DEFAULT_SINK@", "0%"], {})
        self.services.audio_devices.return_value = {"sinks": [], "default": "", "error": "missing pactl"}
        self.assertEqual(self.invoke("list_audio_devices")["error"], "missing pactl")
        self.assertFalse(self.invoke("set_default_audio_device", {"name": "bogus"})["ok"])
        self.assertEqual(self.services.run_command.call_count, 1)


class SelectionTests(unittest.TestCase):
    def setUp(self):
        self.adapter = Mock()
        self.adapter.focus_window.return_value = True
        self.adapter.clipboard_snapshot.return_value = "  original\n"
        self.adapter.clipboard_get.side_effect = ["  original\n", "fresh", "fresh", "  original\n"]
        self.adapter.clipboard_set.return_value = {"ok": True}
        self.send = Mock(return_value={"ok": True})
        self.focus = Mock(return_value=7)

    def read(self, permissions=None, **params):
        return read_focused_text(self.adapter, permissions=permissions or {},
                                 send_key=self.send, focused_window=self.focus,
                                 sleep=lambda _: None, **params)

    def test_copies_once_and_restores_exact_whitespace(self):
        result = self.read(window_id=7, max_chars=3)
        self.assertEqual(result["output"], {"text": "fre", "chars": 5, "truncated": True,
                                           "source": "clipboard", "clipboard_restored": True})
        self.adapter.focus_window.assert_called_once_with("7")
        self.adapter.clipboard_set.assert_called_once_with("  original\n")
        self.assertEqual(self.send.call_args_list, [
            call("a", ("ctrl",)), call("c", ("ctrl",)), call("Left", ())])

    def test_direct_calls_are_permission_checked(self):
        for flag in ("enabled", "allow_input", "allow_clipboard", "allow_windows"):
            self.assertEqual(self.read({flag: False}, window_id=7)["code"], "forbidden")
        self.assertEqual(self.read(window_id=True)["code"], "invalid_request")
        self.assertEqual(self.adapter.mock_calls, [])
        self.send.assert_not_called()

    def test_failed_snapshot_never_sends_keys(self):
        self.adapter.clipboard_snapshot.side_effect = RuntimeError("private clipboard")
        result = self.read()
        self.assertEqual(result["code"], "unavailable")
        self.assertNotIn("private", str(result))
        self.send.assert_not_called()
        self.adapter.clipboard_set.assert_not_called()

    def test_no_copy_when_focus_changed(self):
        self.focus.side_effect = [7, 8, 8]
        self.assertEqual(self.read(window_id=7)["code"], "changed")
        self.send.assert_called_once_with("a", ("ctrl",))
        self.adapter.clipboard_set.assert_not_called()

    def test_unchanged_selection_and_failed_reads_never_return_prior_content(self):
        for value in ("  original\n", RuntimeError("read failed")):
            self.adapter.clipboard_get.side_effect = ["  original\n", value]
            result = self.read()
            self.assertFalse(result["ok"])
            self.assertNotIn("original", str(result))
        self.adapter.clipboard_set.assert_not_called()

    def test_an_intervening_copy_is_left_intact(self):
        self.adapter.clipboard_get.side_effect = ["  original\n", "fresh", "another copy"]
        self.assertEqual(self.read()["code"], "changed")
        self.adapter.clipboard_set.assert_not_called()

    def test_collapse_failure_still_restores_the_clipboard(self):
        self.send.side_effect = [{"ok": True}, {"ok": True}, RuntimeError("key unavailable")]
        self.assertTrue(self.read()["ok"])
        self.adapter.clipboard_set.assert_called_once_with("  original\n")

    def test_restore_failure_is_reported(self):
        self.adapter.clipboard_set.return_value = {"ok": False}
        self.assertEqual(self.read()["code"], "restore_failed")
        self.adapter.clipboard_set.assert_called_once_with("  original\n")
