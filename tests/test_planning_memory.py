from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from aif.planning import (
    PlanMemory, PlanNode, PlanRun, PlanSearch, PlanService, PlanStatus,
    Postcondition, TaskPlan,
)


class MemoryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.memory = PlanMemory(Path(self.temp.name) / "memory.db")

    def tearDown(self):
        self.temp.cleanup()

    def test_successful_plan_is_recalled_and_templated(self):
        plan = TaskPlan("p", "打开浏览器搜索资料", [
            PlanNode("n", "打开浏览器", capability="open_url",
                     arguments={"url": "https://example.com"},
                     verify=(Postcondition("url", "example.com"),))])
        run = PlanRun(plan=plan, status=PlanStatus.SUCCEEDED,
                      started_at=1.0, finished_at=1.2)
        self.memory.remember(plan, run, tools=["open_url"])
        hits = self.memory.recall("打开浏览器搜索资料")
        self.assertTrue(hits)
        self.assertGreaterEqual(hits[0].similarity, 0.4)
        template = self.memory.template("打开浏览器搜索资料")
        self.assertIsNotNone(template)
        self.assertEqual(template.nodes[0].capability, "open_url")
        self.assertEqual(template.nodes[0].status.value, "pending")
        self.assertEqual(self.memory.stats()["successes"], 1)

    def test_failed_plan_is_not_preferred(self):
        plan = TaskPlan("p", "打开浏览器", [
            PlanNode("n", "打开浏览器", capability="open_url")])
        self.memory.remember(plan, PlanRun(plan=plan, status=PlanStatus.FAILED,
                                           started_at=1.0, finished_at=1.1))
        self.assertIsNone(self.memory.template("打开浏览器"))
        hits = self.memory.recall("打开浏览器")
        self.assertEqual(hits[0].success_rate, 0.0)

    def test_explicit_feedback_adjusts_case(self):
        plan = TaskPlan("p", "打开浏览器", [
            PlanNode("n", "打开浏览器", capability="open_url")])
        self.memory.remember(plan, PlanRun(plan=plan, status=PlanStatus.SUCCEEDED,
                                           started_at=1.0, finished_at=1.1))
        hit = self.memory.recall("打开浏览器")[0]
        self.assertTrue(self.memory.feedback(hit.id, positive=False))
        self.assertEqual(self.memory.stats()["failures"], 1)

    def test_service_records_run_outcome(self):
        plan = TaskPlan("p", "普通任务", [
            PlanNode("n", "普通任务", capability="echo")])

        def execute(node, context):
            return {"ok": True, "output": "ok"}

        service = PlanService(memory=self.memory)
        run = service.run(plan, execute, persist=False)
        self.assertEqual(run.status.value, "succeeded")
        self.assertEqual(self.memory.stats()["successes"], 1)


class SearchTests(unittest.TestCase):
    def test_critic_prefers_verified_plan(self):
        from aif.planning import PlanCritic

        plain = TaskPlan("a", "g", [PlanNode("n", "g", capability="echo")])
        verified = TaskPlan("b", "g", [PlanNode(
            "n", "g", capability="echo",
            verify=(Postcondition("text", "ok"),))])
        critic = PlanCritic()
        self.assertGreater(critic.score(verified).total,
                           critic.score(plain).total)

    def test_search_deduplicates_candidates(self):
        class Planner:
            max_nodes = 12

            def plan(self, goal, **kwargs):
                return TaskPlan("p", goal, [
                    PlanNode("n", goal, capability="echo")])

            def fallback(self, goal, **kwargs):
                return self.plan(goal)

        search = PlanSearch(planner=Planner(), samples=3)
        plan = search.search("g", tools=[{"function": {"name": "echo"}}])
        self.assertEqual(len(plan.nodes), 1)

    def test_search_prefers_a_successful_memory_case(self):
        class Planner:
            max_nodes = 12

            def plan(self, goal, **kwargs):
                return TaskPlan("bad", goal, [
                    PlanNode("bad", goal, capability="missing")])

            def fallback(self, goal, **kwargs):
                return self.plan(goal)

        with tempfile.TemporaryDirectory() as temp:
            memory = PlanMemory(Path(temp) / "memory.db")
            good = TaskPlan("good", "打开浏览器", [
                PlanNode("n", "打开浏览器", capability="echo")])
            memory.remember(good, PlanRun(plan=good, status=PlanStatus.SUCCEEDED,
                                          started_at=1.0, finished_at=1.1))
            plan = PlanSearch(planner=Planner(), memory=memory,
                              samples=1).search(
                "打开浏览器", tools=[{"function": {"name": "echo"}}])
            self.assertNotEqual(plan.plan_id, "good")
            self.assertEqual(plan.nodes[0].capability, "echo")


if __name__ == "__main__":
    unittest.main()
