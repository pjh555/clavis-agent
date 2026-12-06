from __future__ import annotations

import tempfile
import threading
import time
import unittest
from pathlib import Path

from aif.adapters import (
    AndroidSnapshot, AndroidVerifier, CompositeVerifier, LinuxSnapshot,
    LinuxVerifier,
)
from aif.adapters.base import GenericVerifier
from aif.planning import (
    Evidence, NodeKind, PlanNode, PlanRun, Postcondition, TaskPlan,
)
from aif.planning.runtime import NodeContext, NodeResult


def context(node: PlanNode) -> NodeContext:
    plan = TaskPlan("p", "g", [node])
    return NodeContext(node=node, run=PlanRun(plan=plan),
                       cancel=threading.Event(),
                       deadline=time.monotonic() + 5)


def node(*conditions: Postcondition, platform: str = "") -> PlanNode:
    return PlanNode("n", "goal", verify=tuple(conditions),
                    metadata={"platform": platform} if platform else {})


class AndroidVerifierTests(unittest.TestCase):
    def test_foreground_text_element_and_media(self):
        verifier = AndroidVerifier(lambda: AndroidSnapshot(
            foreground={"package": "com.android.settings",
                        "activity": "com.android.settings/.Settings"},
            nodes=[{"text": "WLAN", "state": {"checked": False}}],
            media={"playing": True, "title": "Test Song"},
        ))
        item = node(
            Postcondition("foreground", {"package": "com.android.settings"}),
            Postcondition("text", "WLAN"),
            Postcondition("element", {"text": "WLAN", "state": {"checked": False}}),
            Postcondition("media", {"playing": True, "title": "Test"}),
        )
        result = verifier.verify(item, NodeResult(True), context(item))
        self.assertTrue(result.ok, result.reason)
        self.assertGreaterEqual(len(result.evidence), 4)

    def test_observation_text_uses_tool_output(self):
        verifier = AndroidVerifier(lambda: AndroidSnapshot())
        item = node(Postcondition("text", "package/activity"), platform="android")
        item.capability = "android_current_activity"
        result = NodeResult(True, output=(
            "topResumedActivity=ActivityRecord{1 u0 "
            "com.android.droidloom.home/.HomeActivity t2}"))
        verified = verifier.verify(item, result, context(item))
        self.assertTrue(verified.ok, verified.reason)
        self.assertTrue(verified.evidence)

    def test_custom_observation_postcondition_passes(self):
        verifier = AndroidVerifier(lambda: AndroidSnapshot())
        item = node(Postcondition("custom", "returns current activity/package"),
                    platform="android")
        item.capability = "android_ui_dump"
        verified = verifier.verify(item, NodeResult(True, output={"nodes": []}),
                                    context(item))
        self.assertTrue(verified.ok, verified.reason)
        self.assertTrue(verified.evidence)

    def test_failure_reports_reason(self):
        verifier = AndroidVerifier(lambda: AndroidSnapshot(
            foreground={"package": "com.android.settings"}, nodes=[]))
        item = node(Postcondition("text", "Bluetooth"))
        result = verifier.verify(item, NodeResult(True), context(item))
        self.assertFalse(result.ok)
        self.assertIn("Bluetooth", result.reason)


class LinuxVerifierTests(unittest.TestCase):
    def test_window_text_url_and_file(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "out.txt"
            path.write_text("ok")
            verifier = LinuxVerifier(lambda: LinuxSnapshot(
                window={"title": "Clavis", "app_id": "quickshell"},
                a11y_text="Settings dialog",
                url="https://example.com/docs",
            ))
            item = node(
                Postcondition("foreground", {"title": "Clavis"}),
                Postcondition("text", "Settings"),
                Postcondition("url", "example.com"),
                Postcondition("file", str(path)),
            )
            result = verifier.verify(item, NodeResult(True), context(item))
            self.assertTrue(result.ok, result.reason)
            self.assertGreaterEqual(len(result.evidence), 4)

    def test_url_failure(self):
        verifier = LinuxVerifier(lambda: LinuxSnapshot(url="https://example.com/"))
        item = node(Postcondition("url", "github.com"))
        result = verifier.verify(item, NodeResult(True), context(item))
        self.assertFalse(result.ok)


class CompositeVerifierTests(unittest.TestCase):
    def test_dispatch_by_metadata_and_default(self):
        android = AndroidVerifier(lambda: AndroidSnapshot(
            foreground={"package": "com.android.settings"}))
        linux = LinuxVerifier(lambda: LinuxSnapshot(
            window={"title": "Clavis"}))
        composite = CompositeVerifier({"android": android, "linux": linux})

        android_node = node(Postcondition("foreground", "com.android.settings"),
                            platform="android")
        linux_node = node(Postcondition("window", {"title": "Clavis"}),
                          platform="linux")
        self.assertTrue(composite.verify(
            android_node, NodeResult(True), context(android_node)).ok)
        self.assertTrue(composite.verify(
            linux_node, NodeResult(True), context(linux_node)).ok)


class GenericVerifierTests(unittest.TestCase):
    def test_text_accepts_list_output(self):
        item = node(Postcondition("text", "query"))
        result = NodeResult(True, output=[
            {"title": "Clavis Agent", "snippet": "A desktop agent"},
            {"title": "Docs", "snippet": "Reference"},
        ])
        verified = GenericVerifier().verify(item, result, context(item))
        self.assertTrue(verified.ok, verified.reason)

    def test_foreground_accepts_string_output(self):
        item = node(Postcondition("foreground", "com.android.droidloom"))
        result = NodeResult(True, output=(
            "topResumedActivity=ActivityRecord{158364724 u0 "
            "com.android.droidloom.home/.HomeActivity t2}"))
        verified = GenericVerifier().verify(item, result, context(item))
        self.assertTrue(verified.ok, verified.reason)

    def test_text_rejects_empty_output(self):
        item = node(Postcondition("text", "query"))
        verified = GenericVerifier().verify(
            item, NodeResult(True, output=[]), context(item))
        self.assertFalse(verified.ok)
        self.assertIn("text output missing", verified.reason)


class SubplanTests(unittest.TestCase):
    def test_terminal_composition_builds_platform_executor(self):
        from aif.capability import Capability, CapabilityRegistry
        from aif.planning import PlanService
        from aif.terminal.planning_composition import (
            PlanningSnapshotPorts, run_plan,
        )
        registry = CapabilityRegistry()
        registry.register(Capability(
            "echo", handler=lambda args: {"ok": True, "output": args}))
        item = node(Postcondition("foreground", "com.android.settings"),
                    platform="android")
        item.capability = "echo"
        item.arguments = {"x": 1}
        ports = PlanningSnapshotPorts(
            android=lambda: AndroidSnapshot(
                foreground={"package": "com.android.settings"}))
        run = run_plan(PlanService(), TaskPlan("p", "g", [item]), registry,
                       ports, session_id="s", task_id="t", persist=False)
        self.assertEqual(run.status.value, "succeeded")
        self.assertEqual(len(item.evidence), 1)

    def test_capability_and_adapter_verifier_together(self):
        from aif.capability import Capability, CapabilityRegistry
        from aif.planning import CapabilityPlanExecutor, PlanRuntime

        registry = CapabilityRegistry()
        registry.register(Capability(
            "echo", handler=lambda args: {"ok": True, "output": args}))
        android = AndroidVerifier(lambda: AndroidSnapshot(
            foreground={"package": "com.android.settings"}))
        composite = CompositeVerifier({"android": android})
        item = node(Postcondition("foreground", "com.android.settings"),
                    platform="android")
        item.capability = "echo"
        item.arguments = {"x": 1}
        run = PlanRuntime(max_workers=1).run(
            TaskPlan("p", "g", [item]),
            CapabilityPlanExecutor(registry, verifier=composite.verify))
        self.assertEqual(run.status.value, "succeeded")
        self.assertEqual(len(item.evidence), 1)

    def test_nested_plan_runs_and_returns_evidence(self):
        from aif.planning import SubplanExecutor, PlanRuntime
        child = PlanNode("c1", "child", capability="x")
        child_plan = TaskPlan("child", "child", [child])
        outer = PlanNode(
            "s1", "subplan", kind=NodeKind.SUBPLAN,
            metadata={"plan": child_plan.as_dict()})
        outer_plan = TaskPlan("outer", "outer", [outer])

        def inner(node, context):
            return NodeResult(True, output={"node": node.id},
                              evidence=[Evidence("text", "test", node.id)])

        run = PlanRuntime(max_workers=1).run(
            outer_plan, SubplanExecutor(inner, runtime=PlanRuntime(max_workers=1)))
        self.assertEqual(run.status.value, "succeeded")
        self.assertTrue(outer.result["status"] == "succeeded")
        self.assertEqual(len(outer.evidence), 1)


if __name__ == "__main__":
    unittest.main()
