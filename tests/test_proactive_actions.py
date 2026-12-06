from __future__ import annotations

import unittest

from aif.proactive.actions import (
    ActRequest, ProactiveActionPolicy, ProactiveActuator, plan_multi_app,
)


class ProactiveActionTests(unittest.TestCase):
    def test_multi_app_plan_is_explicit_and_safe(self):
        plan = plan_multi_app("打开 https://example.com 并回到手机桌面")
        self.assertEqual([item["capability"] for item in plan],
                         ["open_url", "android_keyevent"])
        self.assertEqual(plan_multi_app("打开设置"), [])

    def test_policy_whitelist_and_high_risk(self):
        policy = ProactiveActionPolicy()
        self.assertEqual(policy.decide(ActRequest("focus_window")), "auto")
        self.assertEqual(policy.decide(ActRequest("open_url")), "auto")
        self.assertEqual(policy.decide(ActRequest("send_file_to_device",
                                                  risk="low")), "approval")
        self.assertEqual(policy.decide(ActRequest("unknown_tool")), "deny")
        self.assertEqual(policy.decide(ActRequest("focus_window", risk="high")),
                         "approval")

    def test_assessment_exposes_benefit_and_reversibility(self):
        policy = ProactiveActionPolicy()
        safe = policy.assess(ActRequest("focus_window", benefit="切换窗口"))
        self.assertEqual(safe.decision, "auto")
        self.assertTrue(safe.reversible)
        self.assertEqual(safe.benefit, "切换窗口")
        risky = policy.assess(ActRequest("run_shell", benefit="执行脚本"))
        self.assertEqual(risky.decision, "approval")
        self.assertFalse(risky.reversible)

    def test_cancel_prevents_queued_actions(self):
        calls = []
        actuator = ProactiveActuator(execute=lambda tool, args: calls.append(tool) or {"ok": True})
        actuator.cancel()
        outcomes = actuator.run([ActRequest("focus_window")])
        self.assertEqual(outcomes[0].status, "cancelled")
        self.assertEqual(calls, [])

    def test_verify_failure_is_reported(self):
        actuator = ProactiveActuator(
            execute=lambda tool, args: {"ok": True},
            observe=lambda: {"focused": False},
            verify=lambda request, observation: bool(observation.get("focused")))
        outcomes = actuator.run([ActRequest("focus_window")])
        self.assertEqual(outcomes[0].status, "unverified")

    def test_approval_is_not_executed(self):
        calls = []
        submitted = []
        actuator = ProactiveActuator(
            execute=lambda tool, args: calls.append(tool) or {"ok": True},
            request_approval=lambda request: submitted.append(request.capability) or {
                "ok": True, "task_id": "t1", "approval": {"id": "a1"}})
        outcomes = actuator.run([ActRequest("send_file_to_device")])
        self.assertEqual(outcomes[0].status, "approval")
        self.assertEqual(outcomes[0].result["task_id"], "t1")
        self.assertEqual(calls, [])
        self.assertEqual(submitted, ["send_file_to_device"])


if __name__ == "__main__":
    unittest.main()
