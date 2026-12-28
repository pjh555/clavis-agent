"""Regression tests across the real agent registry, observation store and adapters."""
from __future__ import annotations

import concurrent.futures
import importlib.util
import json
import subprocess
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from aif.capability import CapabilityRegistry, PermissionPolicy
from aif.cognitive.planner import Planner
from aif.cognitive.turn_plan import TurnPlanCompiler
from aif.desktop.protocol import validate_tree
from aif.desktop.qtquick import QtQuickBackend
from aif.desktop.runtime import DesktopRuntime
from aif.desktop.targets import matches, select_window
from aif.protocol import Intent, IntentKind, InteractionContext, RiskLevel
from aif.resources import capability_resources
from aif.taint import SIDE_EFFECTS, UNTRUSTED_SOURCES

TREE, ACT = "desktop_ui_tree", "desktop_ui_action"
QUERY = dict(backend="qtquick", target="settings")


class Buttons:
    def __init__(self):
        self.clicks = 0
        self.on = False
        self.revision = "r1"

    def capture(self, *, target, max_nodes):
        nodes = [
            dict(id="one", object_name="blur", role="checkbox", name="毛玻璃", enabled=True,
                 checked=self.on, actions=["toggle", "focus"]),
            dict(id="two", object_name="apply", role="button", enabled=True, actions=["click"]),
            dict(id="three", object_name="level", role="slider", enabled=True, value=0,
                 minimum=0, maximum=1, actions=["set_value"]),
        ]
        return dict(ok=True, target=target, version=1, revision=self.revision,
                    nodes=nodes[:max_nodes], truncated=len(nodes) > max_nodes)

    def perform(self, *, revision, action, node_id, **kw):
        if revision != self.revision:
            return {"ok": False, "code": "stale_revision", "error": "tree changed"}
        self.clicks += 1
        if action == "toggle":
            self.on = not self.on
        return dict(ok=True, node_id=node_id, action=action)


class SnapshotTests(unittest.TestCase):
    def setUp(self):
        self.buttons = Buttons()
        self.time = 0
        self.service = DesktopRuntime({"qtquick": self.buttons}, clock=lambda: self.time, capacity=2)

    def snapshot(self, **kw):
        return self.service.observe("s", **QUERY, **kw)["output"]["snapshot_id"]

    def test_filtered_authority_and_wrong_session(self):
        token = self.snapshot(query="毛玻", role="CheckBox")
        act = self.service.act
        self.assertEqual(act("s", snapshot_id=token, node_id="two", action="click")["code"],
                         "node_not_found")
        args = dict(snapshot_id=token, node_id="one", action="toggle")
        self.assertEqual(act("anonymous", **args)["code"], "stale_snapshot")
        self.assertFalse(act("s", **args, dry_run=True)["output"]["dispatched"])
        self.assertEqual(self.buttons.clicks, 0)
        self.assertTrue(act("s", **args)["output"]["verified"])
        self.assertEqual(act("s", **args)["code"], "stale_snapshot")

    def test_bound_and_expiry(self):
        first, second, last = self.snapshot(), self.snapshot(), self.snapshot()
        self.assertIsNone(self.service.approval_target(first, "one"))
        self.assertEqual(self.service.approval_target(second, "one")["target"], "settings")
        self.time = 120
        self.assertIsNone(self.service.approval_target(last, "one"))

    def test_concurrent_duplicate(self):
        args = dict(snapshot_id=self.snapshot(), node_id="two", action="click")
        with concurrent.futures.ThreadPoolExecutor(8) as pool:
            replies = list(pool.map(lambda _: self.service.act("s", **args), range(16)))
        self.assertEqual(sum(r["ok"] for r in replies), 1)
        self.assertEqual(self.buttons.clicks, 1)

    def test_stale_and_uncertain_are_consumed(self):
        args = dict(snapshot_id=self.snapshot(), node_id="one", action="toggle")
        self.buttons.revision = "r2"
        self.assertEqual(self.service.act("s", **args)["code"], "stale_revision")
        self.assertEqual(self.buttons.clicks, 0)
        args["snapshot_id"] = self.snapshot()
        self.buttons.perform = Mock(side_effect=TimeoutError)
        self.assertEqual(self.service.act("s", **args)["code"], "unknown_outcome")
        self.assertEqual(self.service.act("s", **args)["code"], "stale_snapshot")
        self.buttons.perform.assert_called_once()

    def test_value_types_and_limits(self):
        args = dict(snapshot_id=self.snapshot(), node_id="three", action="set_value")
        for value in (True, "1", float("nan"), float("inf"), -1, 2, 10**500):
            self.assertEqual(self.service.act("s", value=value, **args)["code"], "invalid_request")
        self.assertEqual(self.buttons.clicks, 0)
        self.assertFalse(self.service.observe("s", **QUERY, max_nodes=True)["ok"])

    def test_unverified_is_distinct_from_failure_or_success(self):
        args = dict(snapshot_id=self.snapshot(), node_id="three", action="set_value", value=1)
        with patch("aif.desktop.runtime.time.sleep"):
            output = self.service.act("s", **args)["output"]
        self.assertTrue(output["dispatched"])
        self.assertIs(output["verified"], False)
        self.assertEqual(self.buttons.clicks, 1)
        args["snapshot_id"] = self.snapshot()
        self.buttons.capture = Mock(side_effect=RuntimeError)
        output = self.service.act("s", **args)["output"]
        self.assertIsNone(output["verified"])
        self.assertEqual(output["readback_error"], "unavailable")
        self.assertEqual(self.buttons.clicks, 2)

    def test_reject_malformed_snapshots(self):
        for update in (dict(id="two"), dict(actions=["eval"]), dict(actions=["scroll"]),
                       dict(minimum="0"), dict(checked=1), dict(enabled="false")):
            tree = self.buttons.capture(target="q", max_nodes=5)
            tree["nodes"][0].update(update)
            self.assertFalse(validate_tree(tree, "q", 5)["ok"])


class TransportTests(unittest.TestCase):
    def test_argv_and_reply_binding(self):
        content = '中文 "text"\n--flags'
        response = dict(version=1, ok=True, target="settings", node_id="n1", action="set_text")
        run = Mock(return_value=SimpleNamespace(returncode=0, stdout=json.dumps(response)))
        backend = QtQuickBackend(path="/my config", run=run)
        args = dict(target="settings", revision="r", node_id="n1", max_nodes=3,
                    action="set_text", value=content)
        self.assertTrue(backend.perform(**args)["ok"])
        argv = run.call_args.args[0]
        self.assertEqual(argv[:-1], ["qs", "ipc", "-p", "/my config", "call", "clavisAgent", "request"])
        self.assertEqual(json.loads(argv[-1])["value"], content)
        self.assertNotIn("shell", run.call_args.kwargs)
        self.assertFalse(backend.perform(**dict(args, node_id="n2"))["ok"])

    def test_transport_failures_and_malformed_replies(self):
        for reason, code in [(subprocess.TimeoutExpired("qs", 5), "timeout"),
                             (FileNotFoundError(), "unavailable")]:
            run = Mock(side_effect=reason)
            result = QtQuickBackend(run=run).capture(target="settings")
            self.assertEqual(result["code"], code)
            run.assert_called_once()
        for data in (b"broken", b"null", b'{"version": 1, "ok": true}', b'{"ok":true}'):
            run = Mock(return_value=SimpleNamespace(returncode=0, stdout=data))
            self.assertEqual(QtQuickBackend(run=run).capture(target="q")["code"], "invalid_response")


class DaemonTests(unittest.TestCase):
    def setUp(self):
        path = Path(__file__).resolve().parents[1] / "clavis-agentd.py"
        loader = importlib.util.spec_from_file_location("_desktop_agentd", path)
        self.daemon = importlib.util.module_from_spec(loader)
        loader.loader.exec_module(self.daemon)

        self.addCleanup(self.daemon._AGENT_RUNTIME.close)
        self.backend = Buttons()
        self.daemon._AGENT_RUNTIME.register(
            "desktop", lambda: DesktopRuntime({"qtquick": self.backend}))
        self.config = {"computer_control": {}, "mcp": {"enabled": False}}
        self.registry = CapabilityRegistry(PermissionPolicy(lambda: self.config))
        self.registry.sync_tool_specs(
            self.daemon._tool_specs(self.config, "test"),
            lambda name, args, session: self.daemon._execute_tool(name, args, self.config, session))
        self.addCleanup(self.registry.shutdown_workers)

    def test_registry_approval_and_new_observations(self):
        self.assertIn("open_app", self.registry.names())
        self.assertIn(TREE, UNTRUSTED_SOURCES)
        self.assertIn(ACT, SIDE_EFFECTS)
        self.assertEqual(capability_resources(ACT), ("desktop",))
        self.assertEqual(self.registry.get(ACT).risk, RiskLevel.HIGH)
        execute = self.registry.execute
        first = execute(TREE, QUERY, session_id="test")
        self.assertTrue(first.ok, first.error)
        token = execute(TREE, QUERY, session_id="test").output["snapshot_id"]
        self.assertNotEqual(first.output["snapshot_id"], token)
        args = dict(snapshot_id=token, node_id="one", action="toggle")
        self.assertEqual(self.daemon._approval_target(ACT, args)["object_name"], "blur")
        self.assertTrue(execute(ACT, args, session_id="test").requires_confirmation)
        self.assertEqual(self.backend.clicks, 0)
        result = execute(ACT, args, session_id="test", confirmed=True)
        self.assertTrue(result.ok, result.error)
        self.assertTrue(result.output["verified"])
        self.assertIsNone(self.daemon._approval_target(ACT, args))

    def test_permissions_are_rechecked_even_for_direct_dispatch(self):
        for disabled in ("allow_windows", "allow_input", "enabled"):
            cfg = {"computer_control": {disabled: False}}
            names = {spec["function"]["name"] for spec in self.daemon._tool_specs(cfg)}
            self.assertNotIn(ACT, names)
            self.assertEqual(TREE in names, disabled == "allow_input")
            self.assertFalse(self.daemon._execute_tool(ACT, {}, cfg)["ok"])
        result = self.daemon._execute_tool(TREE, dict(QUERY, path="/tmp"), self.config)
        self.assertEqual(result["code"], "invalid_request")

    def test_failed_platform_input_is_not_replayed(self):
        platform = Mock()
        platform.type_text.return_value = {"ok": False, "error": "timeout"}
        with patch.object(self.daemon, "aif_runtime", return_value=SimpleNamespace(platform=platform)), \
                patch.object(self.daemon, "_run_command") as fallback:
            self.assertFalse(self.daemon._desktop_type_text(self.config, "hello")["ok"])
            platform.type_text.assert_called_once()
            fallback.assert_not_called()

    def test_failed_click_never_types(self):
        d = self.daemon
        with patch.object(d, "_desktop_guide_step", return_value=dict(ok=True, instruction="write", target="a")), \
                patch.object(d, "_desktop_observe", return_value={}), \
                patch.object(d, "type_text", return_value="hello"), \
                patch.object(d, "locate_a11y", return_value=SimpleNamespace(x=10, y=20, text="a")), \
                patch.object(d, "_desktop_click", return_value={"ok": False, "error": "lost"}), \
                patch.object(d, "_desktop_type_text") as type_into:
            self.assertFalse(d._desktop_guide_execute("write")["ok"])
            type_into.assert_not_called()

    def test_identity_and_planning(self):
        app = dict(name="Editor", id="org.test.Editor.desktop")
        self.assertFalse(matches(dict(app_id="browser", title="Editor"), app))
        self.assertEqual(select_window([dict(id=2, app_id="Editor")], app)["id"], 2)
        context = InteractionContext(environment={"installed_apps": [app]})
        intent = Intent(kind=IntentKind.OPEN_APP, utterance="打开Editor", confidence=0.9,
                        slots={"name": "Editor"})
        plan = Planner().plan(intent, context)
        self.assertEqual(plan.steps[0].capability, "open_app")
        intent = Intent(kind=IntentKind.INPUT_TEXT, utterance="在 Qt Quick 控件树输入文字",
                        confidence=1, slots={"text": "文字"})
        self.assertFalse(Planner().plan(intent, context).direct)


    def test_explicit_tree_requests_survive_turn_compilation(self):
        tools = self.daemon._tool_specs(self.config)
        for goal in ("查看当前窗口的控件树", "查看当前窗口中的 Qt Quick UI 树", "查看窗口中的 AT-SPI 按钮"):
            with self.subTest(goal=goal):
                intent = Intent(kind=IntentKind.CHAT, utterance=goal)
                plan = TurnPlanCompiler().compile(
                    goal=goal, intent=intent, prepared=[], force_model=False, tools=tools,
                    action_plan=Planner().plan(intent, InteractionContext()))
                self.assertEqual(plan.metadata["shape"], "agent")

    def test_ambiguous_dispatch_is_recorded_as_uncertain(self):
        execute = self.registry.execute
        tree = execute(TREE, QUERY, session_id="s").output
        args = dict(snapshot_id=tree["snapshot_id"], node_id="two", action="click")
        self.backend.perform = Mock(return_value={"ok": False, "error": "lost", "code": "timeout"})
        result = execute(ACT, args, session_id="s", confirmed=True)
        self.assertFalse(result.ok)
        self.assertTrue(result.meta["uncertain"])
        self.assertFalse(execute(ACT, args, session_id="s", confirmed=True).ok)
        self.backend.perform.assert_called_once()

    def test_window_pid_survives_the_os_adapter(self):
        from aif.platform.linux import parse_windows
        from aif.terminal.platform_bridge import PlatformToolBridge
        windows = parse_windows('[{"id": 2, "pid": 314, "app_id": "editor"}]')
        bridge = PlatformToolBridge(SimpleNamespace(list_windows=lambda: windows))
        self.assertEqual(bridge.list_windows()["output"][0]["pid"], 314)

    def test_desktop_task_permissions_are_independent_of_android(self):
        cfg = {"computer_control": {"allow_android": False}}
        specs = {spec["function"]["name"]: spec["function"] for spec in self.daemon._tool_specs(cfg)}
        properties = specs["app_task"]["parameters"]["properties"]
        self.assertEqual(properties["backend"]["enum"], ["desktop"])
        policy = PermissionPolicy(lambda: cfg)
        self.assertTrue(policy.check("app_task", arguments={"backend": "desktop"}).allowed)
        for backend in ("android", "auto"):
            self.assertFalse(policy.check("app_task", arguments={"backend": backend}).allowed)
        cfg["computer_control"]["allow_input"] = False
        names = {spec["function"]["name"] for spec in self.daemon._tool_specs(cfg)}
        self.assertNotIn("app_task", names)
        self.assertIn(TREE, names)
        self.assertNotIn(ACT, names)
