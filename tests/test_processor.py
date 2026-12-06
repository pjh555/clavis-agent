from __future__ import annotations

import unittest

from aif.agents import (AgentProcessor, ProcessingPhase, ProcessingStrategy)


class AgentProcessorTests(unittest.TestCase):
    def test_phases_run_in_order_with_dependencies(self):
        strategies = {
            ProcessingPhase.OBSERVE: [ProcessingStrategy(
                "observe", lambda state: {"seen": True}, provides=("seen",))],
            ProcessingPhase.PLAN: [ProcessingStrategy(
                "plan", lambda state: {"plan": "p"}, requires=("seen",),
                provides=("plan",))],
        }
        processor = AgentProcessor(strategies, clock=lambda: 5.0)
        result = processor.run({})
        self.assertEqual(result.status, "done")
        self.assertEqual(result.state["plan"], "p")
        self.assertEqual([item["phase"] for item in result.trace],
                         ["observe", "plan"])

    def test_missing_dependency_is_reported_without_running(self):
        ran = []
        strategies = {ProcessingPhase.PLAN: [ProcessingStrategy(
            "plan", lambda state: ran.append(1) or {}, requires=("missing",))]}
        result = AgentProcessor(strategies).run({})
        self.assertEqual(result.status, "error")
        self.assertIn("missing", result.error)
        self.assertFalse(ran)

    def test_waiting_result_stops_remaining_phases(self):
        ran = []
        strategies = {
            ProcessingPhase.OBSERVE: [ProcessingStrategy(
                "observe", lambda state: {"status": "waiting"})],
            ProcessingPhase.PLAN: [ProcessingStrategy(
                "plan", lambda state: ran.append(1) or {})],
        }
        result = AgentProcessor(strategies).run({})
        self.assertEqual(result.status, "waiting")
        self.assertFalse(ran)


if __name__ == "__main__":
    unittest.main()
