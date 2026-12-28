from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from aif.capability_learning import CapabilityLearner
from aif.capability_semantics import CapabilityRegistrySemantics
from aif.planning.models import NodeKind, NodeStatus, PlanNode, TaskPlan
from aif.planning.runtime import PlanRun


class CapabilityLearningTests(unittest.TestCase):
    def test_kernel_scm_is_wired_into_summary(self):
        with tempfile.TemporaryDirectory() as temp:
            learner = CapabilityLearner(Path(temp) / "aif.sqlite3")
            for attempt, ok in enumerate((True, True, False, True), start=1):
                node = PlanNode("a", "x", capability="app_task")
                node.attempts = attempt
                node.status = NodeStatus.DONE if ok else NodeStatus.FAILED
                node.started_at = 10.0
                node.finished_at = 10.2 * attempt
                node.result = {"attempt": attempt, "ok": ok}
                node.error = "" if ok else "temporary failure"
                plan = TaskPlan(f"p{attempt}", "x", [node])
                learner.observe_plan(plan, PlanRun(plan=plan))
            summary = learner.scm_summary("app_task")
            self.assertEqual(summary["name"], "app_task")
            self.assertIsNotNone(summary["kernel"])
            self.assertGreaterEqual(summary["kernel_samples"], 3)
            self.assertIsNotNone(summary["latent"])
            self.assertIn("success", summary["kernel"]["features"])
            self.assertIsNotNone(summary["counterfactual"])
            self.assertEqual(summary["stats"]["samples"], 4)

    def test_offline_mode_keeps_stats_without_online_causal_fits(self):
        with tempfile.TemporaryDirectory() as temp:
            learner = CapabilityLearner(
                Path(temp) / "aif.sqlite3", online_causal=False)
            for attempt, ok in enumerate((True, True, False), start=1):
                node = PlanNode("a", "x", capability="app_task")
                node.status = NodeStatus.DONE if ok else NodeStatus.FAILED
                node.started_at = 10.0
                node.finished_at = 10.1 * attempt
                node.result = {"attempt": attempt, "ok": ok}
                plan = TaskPlan(f"p{attempt}", "x", [node])
                learner.observe_plan(plan, PlanRun(plan=plan))
            self.assertEqual(learner.stats("app_task")["samples"], 3)
            summary = learner.scm_summary("app_task")
            self.assertIsNone(summary["kernel"])
            self.assertIsNone(summary["latent"])
            samples = learner.discovery.discover(
                "app_task", method="linear", max_cond=0)
            self.assertEqual(samples.samples, 0)

    def test_causal_discovery_receives_plan_transitions(self):
        with tempfile.TemporaryDirectory() as temp:
            learner = CapabilityLearner(Path(temp) / "aif.sqlite3")
            for attempt in range(1, 31):
                node = PlanNode("a", "x", capability="app_task")
                node.attempts = attempt
                node.status = NodeStatus.DONE if attempt % 3 else NodeStatus.FAILED
                node.started_at = 10.0
                node.finished_at = 10.0 + 0.1 * attempt
                node.result = {"attempt": attempt, "ok": attempt % 3 != 0}
                node.error = "" if attempt % 3 else "temporary failure"
                plan = TaskPlan(f"p{attempt}", "x", [node])
                learner.observe_plan(plan, PlanRun(plan=plan))
            result = learner.discovery.discover(
                "app_task", method="linear", max_cond=0)
            self.assertGreaterEqual(result.samples, 30)
            self.assertIn("before_success", result.variables)
            self.assertIn("after_success", result.variables)

    def test_multiple_nodes_share_one_statistics_transaction(self):
        with tempfile.TemporaryDirectory() as temp:
            learner = CapabilityLearner(Path(temp) / "aif.sqlite3")
            failed = PlanNode("a", "first", capability="app_task")
            failed.status = NodeStatus.FAILED
            failed.error = "permission denied"
            retry = PlanNode("b", "second", capability="app_task")
            retry.status = NodeStatus.DONE
            retry.result = {"foreground_after": "Editor"}
            plan = TaskPlan("p", "x", [failed, retry])
            learner.observe_plan(plan, PlanRun(plan=plan))
            stats = learner.stats("app_task")
            self.assertEqual((stats["samples"], stats["successes"], stats["failures"]), (2, 1, 1))
            claims = {claim.name for claim in learner.causal.claims("app_task")}
            self.assertTrue({"permission_granted", "foreground_changed"} <= claims)

    def test_observe_and_apply(self):
        with tempfile.TemporaryDirectory() as temp:
            learner = CapabilityLearner(Path(temp) / "aif.sqlite3")
            plan = TaskPlan("p", "x", [PlanNode("a", "x", capability="app_task")])
            for node, status in zip(plan.nodes, (NodeStatus.DONE,
                                                 NodeStatus.FAILED)):
                node.status = status
                node.started_at = 0.0
                node.finished_at = 1.2
            run = PlanRun(plan=plan)
            learner.observe_plan(plan, run)
            # The learned table records one success and one failure for app_task.
            stats = learner.stats("app_task")
            self.assertEqual(stats["samples"], 1)
            self.assertEqual(stats["successes"], 1)
            semantics = CapabilityRegistrySemantics.from_names(["app_task"])
            semantics.learner = learner
            applied = semantics.block(["app_task"])
            self.assertIn("observations", applied)

            failed = TaskPlan("p2", "y", [
                PlanNode("b", "y", capability="app_task")])
            failed.nodes[0].status = NodeStatus.FAILED
            failed.nodes[0].error = "permission denied by device"
            learner.observe_plan(failed, PlanRun(plan=failed))
            semantics_for_learned = CapabilityRegistrySemantics.from_names(
                ["app_task"], learner=learner)
            learned = semantics_for_learned.describe("app_task")
            self.assertIn("permission_granted", learned.preconditions)


if __name__ == "__main__":
    unittest.main()
