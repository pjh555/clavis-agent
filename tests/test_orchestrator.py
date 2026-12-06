from __future__ import annotations

import unittest

from aif.agents import AgentOrchestrator
from aif.observability import Metrics
from aif.surfaces.apps import resolve_app


class OrchestratorTests(unittest.TestCase):
    def test_primary_agent_selected(self):
        identity = resolve_app({"app_id": "com.tencent.tmgp.sgame", "title": "王者荣耀"})
        plan = AgentOrchestrator().plan(identity, "开始游戏")
        self.assertEqual(plan["primary"], "gaming")
        self.assertTrue(plan["assignments"])

    def test_specialist_delegation_on_cross_app_goal(self):
        identity = resolve_app({"app_id": "ai.opencode.desktop", "title": "OpenCode"})
        plan = AgentOrchestrator().plan(identity, "边写代码边听音乐")
        keys = [item["agent_key"] for item in plan["assignments"]]
        self.assertIn("coding", keys)
        self.assertIn("music", keys)

    def test_trace_records_graph_nodes(self):
        identity = resolve_app({"app_id": "wps", "title": "周报.docx"})
        plan = AgentOrchestrator().plan(identity, "总结")
        nodes = [item["node"] for item in plan.get("trace", [])]
        self.assertIn("select", nodes)
        self.assertIn("delegate", nodes)


class MetricsTests(unittest.TestCase):
    def test_counters_and_percentiles(self):
        metrics = Metrics()
        for value in (10, 20, 30, 40, 100):
            metrics.observe("turn", value)
        snap = metrics.snapshot()
        self.assertEqual(snap["metrics"]["turn"]["count"], 5)
        self.assertGreaterEqual(snap["metrics"]["turn"]["p95_ms"], 40)

    def test_errors_are_captured(self):
        metrics = Metrics()
        metrics.observe("turn", 5, error="boom")
        self.assertEqual(metrics.snapshot()["errors"][0]["error"], "boom")


if __name__ == "__main__":
    unittest.main()
