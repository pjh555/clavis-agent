from __future__ import annotations

import unittest

from aif.capability import Capability, CapabilityRegistry, PermissionPolicy
from aif.exec_policy import ExecPolicy
from aif.planning.executor import CapabilityPlanExecutor
from aif.planning.models import TaskPlan, PlanNode, NodeStatus
from aif.policy import PolicyEngine, PolicyRequest
from aif.taint import TaintTracker


class _BrokenPolicy:
    def decide(self, request: PolicyRequest):
        raise RuntimeError("policy backend unavailable")

    def check(self, *args, **kwargs):
        raise RuntimeError("policy backend unavailable")


class PolicyBoundaryTests(unittest.TestCase):
    def test_registry_applies_taint_before_dispatch(self):
        calls = []
        registry = CapabilityRegistry(PolicyEngine(
            PermissionPolicy(lambda: {}), ExecPolicy(lambda: {})))
        registry.register(Capability(
            "run_shell", side_effect=True,
            handler=lambda args: calls.append(args) or {"ok": True}))
        taint = TaintTracker(mode="deny")
        taint.sources.add("web_search")
        result = registry.execute("run_shell", {"command": "id"}, taint=taint)
        self.assertFalse(result.ok)
        self.assertIn("外部内容", result.error)
        self.assertEqual(calls, [])

    def test_config_exception_is_fail_closed(self):
        calls = []
        def broken_config():
            raise RuntimeError("config unavailable")
        registry = CapabilityRegistry(PermissionPolicy(broken_config))
        registry.register(Capability(
            "echo", handler=lambda args: calls.append(args) or {"ok": True}))
        result = registry.execute("echo", {})
        self.assertFalse(result.ok)
        self.assertIn("策略配置读取失败", result.error)
        self.assertEqual(calls, [])

    def test_policy_exception_is_fail_closed(self):
        calls = []
        registry = CapabilityRegistry(_BrokenPolicy())
        registry.register(Capability(
            "echo", handler=lambda args: calls.append(args) or {"ok": True}))
        result = registry.execute("echo", {})
        self.assertFalse(result.ok)
        self.assertIn("策略评估失败", result.error)
        self.assertEqual(calls, [])

    def test_plan_executor_passes_taint_context(self):
        calls = []
        registry = CapabilityRegistry(PolicyEngine(
            PermissionPolicy(lambda: {}), ExecPolicy(lambda: {})))
        registry.register(Capability(
            "run_shell", side_effect=True,
            handler=lambda args: calls.append(args) or {"ok": True}))
        taint = TaintTracker(mode="deny")
        taint.sources.add("read_url")
        executor = CapabilityPlanExecutor(registry, taint_tracker=taint)
        plan = TaskPlan("p1", "goal", [
            PlanNode("a", "run", capability="run_shell",
                     arguments={"command": "id"})], task_id="t1")
        from aif.planning.runtime import PlanRuntime
        run = PlanRuntime(max_workers=1).run(plan, executor)
        self.assertEqual(run.plan.nodes[0].status, NodeStatus.FAILED)
        self.assertEqual(calls, [])


if __name__ == "__main__":
    unittest.main()
