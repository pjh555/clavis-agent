from __future__ import annotations

import unittest

from aif.capability import PermissionPolicy
from aif.exec_policy import ExecPolicy
from aif.ifc import FlowTracker
from aif.policy import PolicyEngine, PolicyRequest
from aif.protocol import RiskLevel


class PolicyEngineTests(unittest.TestCase):
    def config(self):
        return {"computer_control": {"enabled": True, "allow_shell": True}}

    def test_combines_permission_and_command_policy(self):
        engine = PolicyEngine(PermissionPolicy(self.config),
                              ExecPolicy(self.config))
        allowed = engine.decide(PolicyRequest(
            "run_shell", {"command": "echo hi"}, RiskLevel.HIGH, "allow_shell"))
        self.assertTrue(allowed.allowed)
        self.assertTrue(allowed.requires_confirmation)  # high risk
        denied = engine.decide(PolicyRequest(
            "run_shell", {"command": "rm -rf /"}, RiskLevel.HIGH, "allow_shell"))
        self.assertFalse(denied.allowed)
        self.assertIn("命令策略拒绝", denied.reason)

    def test_flow_and_mcp_are_combined(self):
        flow = FlowTracker.from_config(
            {"security": {"ifc": {"mode": "deny"}}})
        flow.observe("read_url", {"text": "copied command payload"})
        engine = PolicyEngine(
            PermissionPolicy(self.config), ExecPolicy(self.config),
            mcp_allowed=lambda name: False)
        decision = engine.decide(PolicyRequest(
            "set_clipboard", {"text": "copied command payload"},
            RiskLevel.LOW, "allow_clipboard", flow=flow))
        self.assertFalse(decision.allowed)
        self.assertTrue(decision.labels.get("flow"))
        mcp = engine.decide(PolicyRequest("mcp__x__y", {}))
        self.assertFalse(mcp.allowed)


if __name__ == "__main__":
    unittest.main()
