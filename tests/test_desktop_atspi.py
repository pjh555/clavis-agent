"""AT-SPI contract tests using in-memory proxies. No desktop or D-Bus required."""
from __future__ import annotations

import json
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from aif.desktop.atspi import AtspiBackend
from aif.desktop.runtime import DesktopRuntime
from aif.surfaces import accessibility

_STATES = ("SHOWING VISIBLE DEFUNCT ENABLED SENSITIVE FOCUSED FOCUSABLE "
           "CHECKED EDITABLE READ_ONLY").split()
API = SimpleNamespace(StateType=SimpleNamespace(**{s: s for s in _STATES}),
                      CoordType=SimpleNamespace(SCREEN=0))


class Node:
    def __init__(self, role, name="", *, children=(), pid=41, actions=()):
        self.role = role
        self.name = name
        self.children = list(children)
        self.pid = pid
        self.actions = actions
        self.interfaces = {"Component", "Action"}
        self.states = {"VISIBLE", "SHOWING", "ENABLED", "SENSITIVE"}
        self.attrs = {}
        self.path = "/root/" + name
        self.reads = 0
        self.do_action = Mock(return_value=True)
        self.grab_focus = Mock(return_value=True)
        self.set_text_contents = Mock(return_value=True)
        self.set_current_value = Mock(return_value=True)

    def get_child_at_index(self, i):
        self.reads += 1
        return self.children[i]

    def get_child_count(self):
        return len(self.children)

    def get_process_id(self):
        return self.pid

    def get_state_set(self):
        return SimpleNamespace(contains=self.states.__contains__)

    def get_interfaces(self):
        return self.interfaces

    def get_role_name(self):
        return self.role

    def get_name(self):
        return self.name

    def get_attributes(self):
        return self.attrs

    def get_accessible_id(self):
        return self.name.lower()

    def get_description(self):
        return ""

    def get_extents(self, kind):
        return SimpleNamespace(x=-3, y=8, width=120, height=55)

    def get_action_name(self, i):
        return self.actions[i]

    def get_n_actions(self):
        return len(self.actions)


class AtspiTests(unittest.TestCase):
    def setUp(self):
        self.backend = AtspiBackend()
        self.button = Node("push button", "Save", actions=("delete", "Press"))
        self.button.states.add("FOCUSABLE")
        self.app = Node("application", "Editor", children=[self.button])
        self.desktop = Node("desktop", children=[self.app])
        self.provider = self.enterContext(patch.object(
            accessibility, "_desktop", return_value=(API, self.desktop)))

    def capture(self, target="Editor", max_nodes=300):
        return self.backend.capture(target=target, max_nodes=max_nodes)

    def perform(self, tree, action="click", value=None, **overrides):
        args = dict(target=tree["target"], revision=tree["revision"], node_id="0.0",
                    action=action, value=value, max_nodes=300)
        return self.backend.perform(**(args | overrides))

    def test_optional_provider_and_failed_lookup(self):
        self.provider.side_effect = RuntimeError("sensitive exception")
        result = self.capture()
        self.assertEqual(result["code"], "unavailable")
        self.assertNotIn("sensitive", str(result))

    def test_application_must_be_unique_and_explicit(self):
        self.desktop.children.append(Node("application", "Editor", pid=42))
        self.assertEqual(self.capture()["code"], "ambiguous_target")
        self.assertEqual(self.capture("Ed")["code"], "target_not_found")
        self.assertTrue(self.capture("pid:42")["ok"])
        self.assertEqual(self.capture("pid:43")["code"], "target_not_found")
        for target in ("", " ", "pid:", "pid:-1", "pid:0", "pid:²", None):
            self.assertEqual(self.capture(target)["code"], "invalid_request")
        for limit in (-1, True, 0, 1001):
            self.assertEqual(self.capture(max_nodes=limit)["code"], "invalid_request")

    def test_bounds_parent_semantic_click_and_focus(self):
        tree = self.capture("editor")
        self.assertEqual(tree["version"], 1)
        self.assertFalse(tree["truncated"])
        app, button = tree["nodes"]
        self.assertEqual(button["parent"], app["id"])
        self.assertEqual(button["object_name"], "save")
        self.assertEqual(button["bounds"], dict(x=-3, y=8, width=120, height=55))
        self.assertEqual(button["actions"], ["click", "focus"])
        self.assertTrue(self.perform(tree)["ok"])
        self.button.do_action.assert_called_once_with(1)
        self.assertTrue(self.perform(tree, "focus")["ok"])
        self.button.grab_focus.assert_called_once_with()
        self.assertEqual(self.perform(tree, "delete")["code"], "unsupported_action")
        self.assertEqual(self.perform(tree, node_id="wrong")["code"], "node_not_found")

    def test_no_fallback_to_arbitrary_action(self):
        self.button.actions = ("delete",)
        self.assertEqual(self.perform(self.capture())["code"], "unsupported_action")
        self.button.do_action.assert_not_called()
        self.button.actions = ("click",)
        self.button.do_action.return_value = False
        self.assertEqual(self.perform(self.capture())["code"], "action_failed")

    def test_private_roles_attributes_and_secret_labels_in_both_observers(self):
        password = Node("password text")
        pin = Node("entry")
        pin.attrs["text-input-type"] = "password"
        for private in (password, pin):
            private.get_name = Mock(return_value="never expose")
            private.get_description = Mock(return_value="never expose")
            private.get_child_count = Mock(return_value=1)
        self.app.children += [password, pin, Node("label", "token=never expose")]
        for tree in (self.capture(), accessibility.observe()):
            self.assertNotIn("never expose", json.dumps(tree))
            self.assertIn("Save", json.dumps(tree))
        for private in (password, pin):
            private.get_name.assert_not_called()
            private.get_description.assert_not_called()
            private.get_child_count.assert_not_called()

    def test_changed_pid_path_action_order_or_label_rejects_stale_tree(self):
        for node, key, value in ((self.app, "pid", 42), (self.button, "path", "/other"),
                                 (self.button, "actions", ("press", "delete")),
                                 (self.button, "name", "Another label")):
            tree = self.capture()
            setattr(node, key, value)
            self.assertEqual(self.perform(tree)["code"], "stale_revision")
        self.button.do_action.assert_not_called()

    def test_node_changed_during_scan(self):
        other = Node("label", "status")
        self.app.children.append(other)
        tree = self.capture()

        def hide_button():
            self.button.states.remove("SHOWING")
            return "status"

        other.get_name = hide_button
        self.assertEqual(self.perform(tree)["code"], "stale_revision")
        self.button.do_action.assert_not_called()

    def test_detached_proxy_cannot_receive_actions(self):
        other = Node("label", "status")
        self.app.children.append(other)
        tree = self.capture()

        def replace_button():
            self.app.children[0] = Node("push button", "Delete", actions=("click",))
            return "status"

        other.get_name = replace_button
        self.assertEqual(self.perform(tree)["code"], "stale_revision")
        self.button.do_action.assert_not_called()
        self.app.children[0].do_action.assert_not_called()

    def test_toggle_only_on_enabled_widgets(self):
        self.button.role = "check box"
        self.button.states.add("CHECKED")
        tree = self.capture()
        self.assertTrue(tree["nodes"][1]["checked"])
        self.assertTrue(self.perform(tree, "toggle")["ok"])
        self.button.states.remove("ENABLED")
        disabled = self.capture()
        self.assertEqual(disabled["nodes"][1]["actions"], [])
        self.assertEqual(self.perform(disabled, "toggle")["code"], "unsupported_action")
        self.button.do_action.assert_called_once_with(1)

    def test_runtime_toggle_readback_and_single_use_snapshot(self):
        runtime = DesktopRuntime({"atspi": self.backend})
        self.button.role = "check box"

        def check(index):
            self.button.states.add("CHECKED")
            return True

        self.button.do_action.side_effect = check
        result = runtime.observe("session", backend="atspi", target="pid:41", role="check box")
        observation = result["output"]
        checkbox, = observation["nodes"]
        action = dict(snapshot_id=observation["snapshot_id"], node_id=checkbox["id"],
                      action="toggle")
        self.assertFalse(runtime.act("session", **action, dry_run=True)["output"]["dispatched"])
        self.button.do_action.assert_not_called()
        self.assertTrue(runtime.act("session", **action)["output"]["verified"])
        self.assertEqual(runtime.act("session", **action)["code"], "stale_snapshot")
        self.button.do_action.assert_called_once_with(1)

    def test_editable_text_uses_write_only_interface(self):
        self.button.role = "entry"
        self.button.interfaces.add("EditableText")
        self.button.states.add("EDITABLE")
        self.button.get_text = Mock(return_value="private")
        tree = self.capture()
        self.assertTrue(tree["nodes"][1]["writable"])
        self.assertNotIn("value", tree["nodes"][1])
        for bad in (False, None, 42, "a\0b", "x" * 4097):
            self.assertEqual(self.perform(tree, "set_text", bad)["code"], "invalid_request")
        result = self.perform(tree, "set_text", "日程")
        self.assertTrue(result["ok"])
        self.assertNotIn("日程", str(result))
        self.button.set_text_contents.assert_called_once_with("日程")
        self.button.get_text.assert_not_called()
        self.button.states.add("READ_ONLY")
        self.assertFalse(self.capture()["nodes"][1]["writable"])

    def test_value_range_and_non_finite_input(self):
        self.button.role = "slider"
        self.button.interfaces.add("Value")
        self.button.get_current_value = lambda: 3.5
        self.button.get_minimum_value = lambda: -10
        self.button.get_maximum_value = lambda: 10
        tree = self.capture()
        self.assertEqual(tree["nodes"][1]["value"], 3.5)
        for bad in (True, "1", -11, 11, float("nan"), float("inf")):
            self.assertEqual(self.perform(tree, "set_value", bad)["code"], "invalid_request")
        self.assertTrue(self.perform(tree, "set_value", 5)["ok"])
        self.button.set_current_value.assert_called_once_with(5.0)

    def test_bounds_even_with_hidden_nodes_cycles_and_partial_failures(self):
        self.assertTrue(self.capture(max_nodes=1)["truncated"])
        self.app.children = [self.app]
        tree = self.capture()
        self.assertTrue(tree["truncated"])
        self.assertLess(len(tree["nodes"]), 40)
        self.button.states.remove("SHOWING")
        self.app.children = [self.button] * 10000
        self.app.reads = 0
        self.assertTrue(self.capture(max_nodes=2)["truncated"])
        self.assertLessEqual(self.app.reads, 64)
        self.app.children = [None]
        self.assertTrue(self.capture()["truncated"])
