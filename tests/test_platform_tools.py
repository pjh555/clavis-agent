from __future__ import annotations

import unittest
from dataclasses import fields
from pathlib import Path

from aif import platform_tools
from aif.platform_tools import (
    ToolServices, execute_tool, reset_tool_stream, set_tool_stream,
)


def services(**overrides) -> ToolServices:
    values = {}
    for item in fields(ToolServices):
        name = item.name
        if name == "state_dir":
            values[name] = Path("/tmp")
        elif name in ("cloud_document_suffixes", "document_suffixes"):
            values[name] = set()
        elif name == "android_keycodes":
            values[name] = {}
        elif name == "parse_arguments":
            values[name] = platform_tools.parse_tool_arguments
        elif name == "session_attachments":
            values[name] = lambda session_id: set()
        elif name == "mcp_config":
            values[name] = lambda config: {"enabled": True}
        elif name == "mcp_allowed":
            values[name] = lambda name, config: True
        elif name == "error":
            values[name] = platform_tools.tool_error
        elif name == "computer_config":
            values[name] = lambda config: {"enabled": True}
        else:
            values[name] = lambda *args, **kwargs: {"ok": True, "output": {}}
    values.update(overrides)
    return ToolServices(**values)


class PlatformToolTests(unittest.TestCase):
    def test_unknown_tool_is_rejected(self):
        result = execute_tool(services(), "missing", {}, {})
        self.assertFalse(result["ok"])
        self.assertIn("未知工具", result["error"])

    def test_delegate_subagents_validates_and_dispatches(self):
        calls = []
        def delegate(goal, specs, **kwargs):
            calls.append((goal, specs, kwargs))
            return {"ok": True, "output": {"results": [{"name": "child"}],
                                           "total": 1}}
        result = execute_tool(
            services(delegate_subagents=delegate), "delegate_subagents",
            {"goal": "review", "subagents": [{"name": "child"}]}, {})
        self.assertTrue(result["ok"])
        self.assertEqual(calls[0][0], "review")
        self.assertEqual(calls[0][1], [{"name": "child"}])
        self.assertEqual(result["output"]["total"], 1)
        bad = execute_tool(
            services(delegate_subagents=delegate), "delegate_subagents",
            {"goal": "review", "subagents": []}, {})
        self.assertFalse(bad["ok"])
        self.assertIn("至少需要一个", bad["error"])

    def test_platform_bridge_is_preferred(self):
        calls = []

        def bridge(method, *args, **kwargs):
            calls.append((method, args))
            return {"ok": True, "output": [{"id": 7}]}

        result = execute_tool(services(platform_call=bridge), "list_windows", {}, {})
        self.assertTrue(result["ok"])
        self.assertEqual(result["output"], [{"id": 7}])
        self.assertEqual(calls, [("list_windows", ())])

    def test_computer_control_disabled_blocks_desktop_tools(self):
        result = execute_tool(
            services(computer_config=lambda config: {"enabled": False}),
            "open_url", {"url": "https://example.com"}, {})
        self.assertFalse(result["ok"])
        self.assertIn("关闭", result["error"])

    def test_mcp_disabled_is_rejected_before_dispatch(self):
        result = execute_tool(
            services(mcp_config=lambda config: {"enabled": False}),
            "mcp__demo__run", {}, {})
        self.assertFalse(result["ok"])
        self.assertIn("MCP", result["error"])

    def test_session_attachment_scope_is_enforced(self):
        result = execute_tool(
            services(attachment_path=lambda raw: Path(raw)),
            "read_attachment", {"path": "/tmp/secret.txt"}, {},
            session_id="s1")
        self.assertFalse(result["ok"])
        self.assertIn("附件", result["error"])

    def test_run_shell_keeps_explicit_permission_gate(self):
        config = {"computer_control": {"enabled": True, "allow_shell": False}}
        result = execute_tool(services(), "run_shell", {"command": "id"}, config)
        self.assertFalse(result["ok"])
        self.assertIn("Shell", result["error"])

    def test_run_shell_streams_lines_when_sink_is_set(self):
        lines = []

        def stream(command, config, *, on_output=None, timeout=None):
            on_output("line-one")
            on_output("line-two")
            return {"ok": True, "output": "line-one\nline-two"}

        token = set_tool_stream(lines.append)
        try:
            result = execute_tool(
                services(stream_command=stream,
                         computer_config=lambda cfg: {"enabled": True,
                                                      "allow_shell": True}),
                "run_shell", {"command": "printf lines"},
                {"computer_control": {"enabled": True, "allow_shell": True}})
        finally:
            reset_tool_stream(token)
        self.assertTrue(result["ok"])
        self.assertEqual(lines, ["line-one", "line-two"])

    def test_read_url_emits_progress_events(self):
        lines = []
        token = set_tool_stream(lines.append)
        try:
            result = execute_tool(
                services(read_url=lambda url: (url, "hello", 5)),
                "read_url", {"url": "https://example.com"},
                {"computer_control": {"enabled": True, "allow_web": True}})
        finally:
            reset_tool_stream(token)
        self.assertTrue(result["ok"])
        self.assertTrue(any("读取 URL" in line for line in lines))
        self.assertTrue(any("网页读取完成" in line for line in lines))

    def test_empty_clipboard_is_a_readable_result(self):
        result = execute_tool(
            services(platform_call=lambda *_: {"ok": True, "output": ""}),
            "get_clipboard", {}, {"computer_control": {"enabled": True}})
        self.assertTrue(result["ok"])
        self.assertIn("剪贴板为空", result["output"])

    def test_read_url_reports_outbound_policy_error(self):
        def reject(url):
            raise ValueError("拒绝访问非公网地址")

        result = execute_tool(
            services(read_url=reject), "read_url",
            {"url": "http://127.0.0.1/"}, {"computer_control": {"enabled": True}})
        self.assertFalse(result["ok"])
        self.assertIn("非公网", result["error"])


if __name__ == "__main__":
    unittest.main()


class DesktopGroundingTests(unittest.TestCase):
    def test_focus_window_uses_grounding_when_id_missing(self):
        from aif.grounding import GroundedElement, GroundedScene

        class Grounding:
            def observe(self, target, *, budget_ms=2000):
                return GroundedScene(target, (
                    GroundedElement("w1", "window", "QQ音乐", (0, 0, 10, 10),
                                    (0, 0), 0.9, "niri", True,
                                    {"window_id": 42}),))

            def locate(self, scene, query):
                return scene.elements[0] if "QQ" in query else None

        calls = []
        svc = services(grounding=Grounding(),
                       platform_call=lambda method, *args: calls.append((method, args)) or {
                           "ok": True, "output": method})
        result = execute_tool(svc, "focus_window", {"title": "QQ音乐"},
                              {"computer_control": {"enabled": True}})
        self.assertTrue(result["ok"])
        self.assertEqual(calls, [("focus_window", ("42",))])


class DesktopClickGroundingTests(unittest.TestCase):
    def test_desktop_click_uses_grounded_center(self):
        from aif.grounding import GroundedElement, GroundedScene

        class Grounding:
            def observe(self, target, *, budget_ms=2000):
                return GroundedScene(target, (
                    GroundedElement("a1", "button", "保存", (10, 20, 30, 10),
                                    (25, 25), 0.9, "a11y", True),))

            def locate(self, scene, query):
                return scene.elements[0] if query == "保存" else None

        calls = []
        svc = services(grounding=Grounding(),
                       run_command=lambda command, config: calls.append(command) or {
                           "ok": True, "output": "ok"})
        result = execute_tool(svc, "desktop_click", {"query": "保存"},
                              {"computer_control": {"enabled": True}})
        self.assertTrue(result["ok"])
        self.assertEqual(calls[0][:4], ["ydotool", "mousemove", "--absolute", "25"])
