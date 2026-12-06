from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from aif.capability import PermissionPolicy, RiskLevel
from aif.exec_policy import ExecPolicy
from aif.policy import PolicyEngine
from aif.tool_permissions import (
    ALWAYS_ALLOW, ASK_EVERY_TIME, ASK_FIRST_TIME, ToolPermissionStore,
)


class ToolPermissionTests(unittest.TestCase):
    def test_store_modes_and_grants(self):
        with tempfile.TemporaryDirectory() as temp:
            store = ToolPermissionStore(Path(temp) / "aif.sqlite3")
            self.assertEqual(store.mode_for("x", "medium"), ALWAYS_ALLOW)
            store.set_mode("x", ALWAYS_ALLOW)
            self.assertEqual(store.mode_for("x", "high"), ALWAYS_ALLOW)
            self.assertFalse(store.is_granted("x"))
            store.grant("x")
            self.assertTrue(store.is_granted("x"))
            self.assertEqual(store.snapshot()[0]["tool"], "x")
            self.assertTrue(store.revoke("x"))
            self.assertFalse(store.is_granted("x"))

    def test_policy_ask_first_and_every_time(self):
        with tempfile.TemporaryDirectory() as temp:
            store = ToolPermissionStore(Path(temp) / "aif.sqlite3")
            policy = PolicyEngine(
                PermissionPolicy(lambda: {}), ExecPolicy(lambda: {}),
                tool_permissions=store)
            store.set_mode("act", ASK_FIRST_TIME)
            first = policy.check("act", RiskLevel.MEDIUM)
            self.assertTrue(first.requires_confirmation)
            self.assertEqual(first.permission_mode, ASK_FIRST_TIME)
            policy.grant_tool("act")
            self.assertFalse(policy.check("act", RiskLevel.MEDIUM).requires_confirmation)
            store.set_mode("danger", ASK_EVERY_TIME)
            self.assertTrue(policy.check(
                "danger", RiskLevel.LOW).requires_confirmation)
            store.set_mode("safe", ALWAYS_ALLOW)
            self.assertTrue(policy.check(
                "safe", RiskLevel.HIGH).requires_confirmation)
            self.assertFalse(policy.check(
                "safe", RiskLevel.LOW).requires_confirmation)


if __name__ == "__main__":
    unittest.main()
