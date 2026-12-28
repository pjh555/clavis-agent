"""Passive desktop sensors and their interaction with approved actions."""
from __future__ import annotations

import io
import json
import queue
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from PIL import Image

from aif.action_context import ActionContext, action_scope
from aif.desktop.atspi import AtspiBackend
from aif.desktop.qtquick import QtQuickBackend
from aif.desktop.runtime import DesktopRuntime
from aif.realtime.perception import DesktopWatch, _capture_frame


def node(key, **fields):
    return dict({"id": key, "role": "checkbox", "name": key, "enabled": True,
                 "checked": False, "actions": ["toggle"]}, **fields)


def frame(*nodes, target="settings", revision="r1"):
    return dict(ok=True, version=1, target=target, revision=revision, nodes=list(nodes),
                truncated=False, writable=True)


class WatchTests(unittest.TestCase):
    def setUp(self):
        self.config = {"computer_control": {}, "realtime": {"enabled": True}}
        self.backend = Mock()
        self.backend.watch.return_value = frame(node("a"))
        self.windows = Mock(return_value=[{"id": 1, "is_focused": True, "app_id": "test", "pid": 42}])
        self.image = Mock(return_value=Image.new("RGB", (64, 36)))
        self.events = queue.Queue()
        self.watch = DesktopWatch(
            DesktopRuntime({"qtquick": self.backend}), lambda: self.config,
            emit=lambda kind, data: self.events.put((kind, data)),
            windows=self.windows, capture_frame=self.image)
        self.addCleanup(self.watch.close)

    def start(self, target="settings", **args):
        return self.watch.start(backend="qtquick", target=target, interval_ms=100, **args)

    def event(self, kind):
        for _ in range(10):
            name, data = self.events.get(timeout=3)
            if name == kind:
                return data
            self.assertIn(name, ("desktop.window", "watch.started"))
        self.fail("Did not receive " + kind)

    def test_window_only_is_default_and_idle_focus_is_suppressed(self):
        watch_id = self.watch.start(interval_ms=100)
        name, ack = self.events.get(timeout=2)
        self.assertEqual(name, "watch.started")
        self.assertEqual(ack["watch_id"], watch_id)
        self.assertFalse(ack["screen"])
        event = self.event("desktop.window")
        self.assertEqual(event["watch_id"], watch_id)
        self.assertEqual(event["window"]["pid"], 42)
        with self.assertRaises(queue.Empty):
            self.events.get(timeout=.24)
        self.windows.return_value = []
        self.assertIsNone(self.event("desktop.window")["window"])
        self.backend.watch.assert_not_called()
        self.image.assert_not_called()

    def test_deltas_include_added_removed_updated_and_order(self):
        self.backend.watch.return_value = frame(node("a"), node("b"))
        self.start()
        snapshot = self.event("ui.snapshot")
        self.assertNotIn("snapshot_id", snapshot)
        self.assertEqual([n["id"] for n in snapshot["nodes"]], ["a", "b"])
        self.backend.watch.return_value = frame(node("a"), node("b"), revision="r2")
        # A changed provider revision alone does not represent a visible change.
        while True:
            try:
                kind, _ = self.events.get(timeout=.22)
            except queue.Empty:
                break
            self.assertEqual(kind, "desktop.window")
        self.backend.watch.return_value = frame(node("c"), node("b", checked=True))
        delta = self.event("ui.delta")
        self.assertEqual(delta["base_revision"], snapshot["revision"])
        self.assertEqual(delta["revision"], 2)
        self.assertEqual(delta["removed"], ["a"])
        self.assertEqual(delta["added"][0]["id"], "c")
        self.assertTrue(delta["updated"][0]["checked"])
        self.assertEqual(delta["order"], ["c", "b"])
        self.backend.watch.return_value = frame(node("b", checked=True), node("c"))
        self.assertEqual(self.event("ui.delta")["order"], ["b", "c"])
        self.backend.watch.return_value = dict(self.backend.watch.return_value, writable=False)
        self.assertFalse(self.event("ui.delta")["writable"])

    def test_passive_stream_never_includes_text_values_or_action_tokens(self):
        nodes = [node(str(i), name="token=not-public") for i in range(29)]
        nodes.append(node("title", role="textbox", value="hidden input", focused=True,
                          name="hidden input", actions=["set_text"]))
        self.backend.watch.return_value = frame(*nodes)
        self.start()
        result = self.event("ui.snapshot")
        context = self.watch.context()
        for data in (result, context):
            for private in ("hidden input", "not-public", "snapshot_id"):
                self.assertNotIn(private, json.dumps(data))
        self.assertEqual(context["ui"]["count"], 30)
        self.assertLessEqual(len(context["ui"]["controls"]), 10)
        self.assertTrue(context["ui"]["controls"][0]["focused"])
        context.clear()
        self.assertIn("ui", self.watch.context())

    def test_screen_opt_in_reports_only_change_fraction_and_region(self):
        self.watch.start(screen=True, interval_ms=100)
        self.assertEqual(self.event("screen.changed")["changed_fraction"], 1)
        image = Image.new("RGB", (64, 36))
        image.paste((255, 0, 0), (0, 0, 32, 18))
        self.image.return_value = image
        changed = self.event("screen.changed")
        self.assertEqual(changed["region"], [0, 0, .5, .5])
        self.assertEqual(changed["changed_fraction"], .25)
        self.assertEqual(set(self.watch.context()["screen"]), {"changed_fraction", "region"})
        self.assertLess(len(json.dumps(changed)), 300)

    def test_grim_uses_stdout_only(self):
        buf = io.BytesIO()
        Image.new("RGB", (2, 2)).save(buf, "PPM")
        with patch("aif.realtime.perception.subprocess.run",
                   return_value=SimpleNamespace(stdout=buf.getvalue())) as run:
            self.assertEqual(_capture_frame(), buf.getvalue())
        self.assertEqual(run.call_args.args[0][-1], "-")
        self.assertTrue(run.call_args.kwargs["check"])

    def test_invalid_or_disabled_subscription_rejected_before_reading(self):
        for args in ({"backend": "unknown"}, {"interval_ms": 0}, {"max_nodes": True},
                     {"target": "a"}, {"screen": 1}, {"backend": "qtquick", "target": " "}):
            with self.subTest(args=args), self.assertRaises(ValueError):
                self.watch.start(**args)
        for section, flag, screen in (("computer_control", "enabled", False),
                                      ("computer_control", "allow_windows", False),
                                      ("computer_control", "allow_translate", True),
                                      ("translation", "enabled", True), ("realtime", "enabled", False)):
            self.config = {section: {flag: False}}
            with self.subTest(flag=flag), self.assertRaises(PermissionError):
                self.watch.start(screen=screen)
        self.windows.assert_not_called()
        self.image.assert_not_called()

    def blocked_reader(self):
        entered, release = threading.Event(), threading.Event()

        def wait(target, **kw):
            if target == "old":
                entered.set()
                release.wait(timeout=4)
            return frame(node(target), target=target)

        self.backend.watch.side_effect = wait
        self.addCleanup(release.set)
        self.start("old")
        self.assertTrue(entered.wait(timeout=2))
        return release

    def test_slow_tree_does_not_block_focus_and_replaced_frames_are_discarded(self):
        release = self.blocked_reader()
        self.assertEqual(self.event("desktop.window")["window"]["id"], "1")
        new_id = self.start("new")
        release.set()
        updated = self.event("ui.snapshot")
        self.assertEqual(updated["watch_id"], new_id)
        self.assertEqual(updated["target"], "new")
        self.assertEqual(updated["nodes"][0]["id"], "new")

    def test_revocation_during_read_clears_context_and_stops_publication(self):
        release = self.blocked_reader()
        self.config["computer_control"]["allow_windows"] = False
        release.set()
        self.assertEqual(self.event("watch.error")["code"], "forbidden")
        self.assertEqual(self.watch.context(), {})
        with self.assertRaises(queue.Empty):
            self.events.get(timeout=.2)

    def test_stop_and_close_suppress_in_flight_frame(self):
        release = self.blocked_reader()
        self.watch.stop()
        self.watch.close()
        release.set()
        self.assertEqual(self.watch.context(), {})
        with self.assertRaises(RuntimeError):
            self.start()
        for thread in self.watch._workers.values():
            thread.join(1)
            self.assertFalse(thread.is_alive())
        self.assertNotIn("ui.snapshot", str(list(self.events.queue)))

    def test_close_during_permission_lookup_prevents_late_start(self):
        entered, release = threading.Event(), threading.Event()

        def blocked_config():
            entered.set()
            release.wait(2)
            return self.config

        watch = DesktopWatch(Mock(), blocked_config, emit=Mock(), windows=self.windows)
        result = []
        def begin():
            try:
                watch.start()
            except RuntimeError:
                result.append("closed")

        thread = threading.Thread(target=begin)
        thread.start()
        self.assertTrue(entered.wait(2))
        watch.close()
        release.set()
        thread.join(2)
        self.assertEqual(result, ["closed"])
        self.windows.assert_not_called()

    def test_provider_error_recovery_resynchronizes_with_a_snapshot(self):
        self.backend.watch.side_effect = [frame(node("a")), RuntimeError("secret message"),
                                         frame(node("z"))]
        self.start()
        self.assertEqual(self.event("ui.snapshot")["revision"], 1)
        error = self.event("watch.error")
        self.assertNotIn("secret", json.dumps(error))
        self.assertNotIn("ui", self.watch.context())
        second = self.event("ui.snapshot")
        self.assertEqual(second["revision"], 2)
        self.assertEqual(second["nodes"][0]["id"], "z")


class SnapshotIsolationTests(unittest.TestCase):
    def test_watch_never_overwrites_pending_action(self):
        backend = Mock()
        backend.capture.return_value = frame(node("a"))
        backend.perform.return_value = {"ok": True}
        backend.watch.return_value = frame(node("b"))
        runtime = DesktopRuntime({"qtquick": backend}, capacity=1)
        args = dict(backend="qtquick", target="settings")
        token = runtime.observe("session", **args)["output"]["snapshot_id"]
        self.assertTrue(runtime.sample(max_nodes=1, **args)["ok"])
        self.assertTrue(runtime.sample(max_nodes=500, **args)["ok"])
        backend.capture.assert_called_once()
        backend.capture.return_value = frame(node("a", checked=True))
        result = runtime.act("session", snapshot_id=token, node_id="a", action="toggle")
        self.assertTrue(result["output"]["verified"])
        backend.perform.assert_called_once()

    def test_old_bridge_no_capture_fallback(self):
        run = Mock(return_value=SimpleNamespace(
            returncode=0, stdout=b'{"ok":false,"version":1,"code":"invalid_request"}'))
        runtime = DesktopRuntime({"qtquick": QtQuickBackend(run=run)})
        result = runtime.sample(backend="qtquick", target="settings")
        self.assertEqual(result["code"], "bridge_upgrade_required")
        run.assert_called_once()
        self.assertEqual(json.loads(run.call_args.args[0][-1])["op"], "watch")

    def test_cancelled_action_cannot_cross_backend_boundary(self):
        backend = Mock()
        backend.capture.return_value = frame(node("a"))
        runtime = DesktopRuntime({"atspi": backend})
        token = runtime.observe("s", backend="atspi", target="settings")["output"]["snapshot_id"]
        with action_scope(ActionContext("op", "t", "s", lambda: True)):
            reply = runtime.act("s", snapshot_id=token, node_id="a", action="toggle")
        self.assertEqual(reply["code"], "cancelled")
        self.assertIsNone(runtime.approval_target(token, "a"))
        backend.perform.assert_not_called()

    def test_interrupt_during_atspi_rescan_prevents_dispatch(self):
        cancelled = threading.Event()
        def scan(*args):
            cancelled.set()
            return frame(node("a")), object()
        with patch("aif.desktop.atspi._scan", side_effect=scan), \
                patch("aif.desktop.atspi._invoke") as dispatch, \
                action_scope(ActionContext("op", "t", "s", cancelled.is_set)):
            reply = AtspiBackend().perform(target="settings", max_nodes=50,
                                           revision="r1", node_id="a", action="toggle")
        self.assertEqual(reply["code"], "cancelled")
        dispatch.assert_not_called()

    def test_interrupt_while_selecting_qs_environment_prevents_subprocess(self):
        cancelled = threading.Event()
        run = Mock()
        backend = QtQuickBackend(run=run, environment=lambda: cancelled.set() or {})
        with action_scope(ActionContext("op", "t", "s", cancelled.is_set)):
            reply = backend.perform(target="settings", max_nodes=50,
                                    revision="r1", node_id="a", action="toggle")
        self.assertEqual(reply["code"], "cancelled")
        run.assert_not_called()
