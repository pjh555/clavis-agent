from __future__ import annotations

import unittest

from aif.agents.orchestrator import AgentOrchestrator


class OrchestratorExecutionTests(unittest.TestCase):
    def test_specialists_run_after_primary(self):
        orchestrator = AgentOrchestrator()
        plan = {"primary": "music", "goal": "play a song",
                "assignments": [{"agent_key": "music"}, {"agent_key": "docs"}]}
        order = []
        result = orchestrator.execute(plan, lambda task: order.append(task.id) or {
            "ok": True, "output": {"app": task.app}})
        self.assertTrue(result["ok"])
        self.assertEqual(order, ["primary", "specialist:docs:1"])
        self.assertEqual(result["tasks"][1]["app"], "docs")

    def test_failed_primary_skips_specialist(self):
        orchestrator = AgentOrchestrator()
        plan = {"primary": "music", "goal": "x",
                "assignments": [{"agent_key": "docs"}]}
        result = orchestrator.execute(plan, lambda task: {"ok": False, "error": "boom"})
        self.assertFalse(result["ok"])
        self.assertEqual(result["tasks"][1]["status"], "skipped")


if __name__ == "__main__":
    unittest.main()
