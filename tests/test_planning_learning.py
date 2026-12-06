from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from aif.events import EventStore
from aif.protocol import Task, TaskStatus
from aif.planning import (
    LearningLoop, NodeStatus, PlanCritic, PlanNode, PlanRun, PlanService,
    PlanStatus, PlanStore, Postcondition, TaskPlan, ValueModel, attribute_run,
    classify_error, FailureKind,
)


class EventLogTests(unittest.TestCase):
    def test_append_and_project(self):
        with tempfile.TemporaryDirectory() as temp:
            store = EventStore(Path(temp) / "events.sqlite3")
            store.append_agent_event("task.created", task_id="t1",
                                     payload={"goal": "test"})
            store.append_agent_event("plan.finished", task_id="t1",
                                     plan_id="p1",
                                     payload={"status": "succeeded"})
            events = store.list_agent_events(task_id="t1")
            self.assertEqual([item["kind"] for item in events],
                             ["task.created", "plan.finished"])
            state = store.project_task("t1")
            self.assertEqual(state["status"], "succeeded")
            self.assertEqual(state["plan_id"], "p1")
            self.assertEqual(store.count_agent_events(), 2)
            store.close()

    def test_task_transitions_are_replayable_from_events(self):
        with tempfile.TemporaryDirectory() as temp:
            store = EventStore(Path(temp) / "events.sqlite3")
            task = Task(task_id="t-replay", session_id="s", goal="replay",
                        status=TaskStatus.PLANNING)
            store.create_task(task)
            self.assertTrue(store.update_task(
                task.task_id, status=TaskStatus.RUNNING))
            self.assertTrue(store.update_task(
                task.task_id, status=TaskStatus.SUCCEEDED))
            state = store.project_task(task.task_id)
            self.assertEqual(state["status"], "succeeded")
            self.assertEqual(store.task_status(task.task_id), "succeeded")
            kinds = [item["kind"] for item in store.list_agent_events(
                task_id=task.task_id)]
            self.assertIn("task.created", kinds)
            self.assertIn("task.updated", kinds)
            store.close()


class ValueModelTests(unittest.TestCase):
    def test_updates_and_capability_stats(self):
        with tempfile.TemporaryDirectory() as temp:
            model = ValueModel(Path(temp) / "value.sqlite3")
            plan = TaskPlan("p", "goal", [
                PlanNode("n", "goal", capability="echo",
                         verify=(Postcondition("text", "ok"),))])
            before = model.predict(plan)
            run = PlanRun(plan=plan, status=PlanStatus.SUCCEEDED,
                          started_at=1.0, finished_at=1.1)
            for node in plan.nodes:
                node.status = NodeStatus.DONE
            update = model.observe(plan, run)
            self.assertEqual(update["updates"], 1)
            self.assertEqual(model.capability_rate("echo"), 1.0)
            self.assertNotEqual(model.predict(plan), before)
            self.assertEqual(model.snapshot()["updates"], 1)

    def test_failure_lowers_capability_rate(self):
        with tempfile.TemporaryDirectory() as temp:
            model = ValueModel(Path(temp) / "value.sqlite3")
            plan = TaskPlan("p", "goal", [
                PlanNode("n", "goal", capability="echo")])
            plan.nodes[0].status = NodeStatus.FAILED
            plan.nodes[0].error = "permission denied"
            run = PlanRun(plan=plan, status=PlanStatus.FAILED,
                          started_at=1.0, finished_at=1.1)
            model.observe(plan, run)
            model.observe(plan, run)
            self.assertEqual(model.capability_rate("echo"), 0.0)
            self.assertIn("echo", model.hints()[0])


class AttributionTests(unittest.TestCase):
    def test_classifies_permission_and_timeout(self):
        self.assertEqual(classify_error("permission denied: allow_shell"),
                         FailureKind.PERMISSION)
        self.assertEqual(classify_error("node budget exhausted"),
                         FailureKind.TIMEOUT)
        self.assertEqual(classify_error("postcondition not satisfied"),
                         FailureKind.VERIFICATION)

    def test_attributes_first_failed_node(self):
        plan = TaskPlan("p", "goal", [
            PlanNode("a", "first", capability="echo"),
            PlanNode("b", "second", capability="echo", depends_on=("a",)),
        ])
        plan.nodes[0].status = NodeStatus.FAILED
        plan.nodes[0].error = "permission denied"
        attribution = attribute_run(PlanRun(
            plan=plan, status=PlanStatus.FAILED,
            started_at=1.0, finished_at=1.1))
        self.assertEqual(attribution.kind, FailureKind.PERMISSION)
        self.assertEqual(attribution.node_id, "a")
        self.assertEqual(attribution.credits["a"], -1.0)


class LearningTests(unittest.TestCase):
    def test_learning_writes_events_and_updates_value(self):
        with tempfile.TemporaryDirectory() as temp:
            store = EventStore(Path(temp) / "events.sqlite3")
            value = ValueModel(Path(temp) / "value.sqlite3")
            loop = LearningLoop(store, value)
            plan = TaskPlan("p", "goal", [
                PlanNode("n", "goal", capability="echo")])
            plan.nodes[0].status = NodeStatus.FAILED
            plan.nodes[0].error = "postcondition not satisfied"
            attribution = loop.observe(plan, PlanRun(
                plan=plan, status=PlanStatus.FAILED,
                started_at=1.0, finished_at=1.1))
            self.assertEqual(attribution.kind, FailureKind.VERIFICATION)
            self.assertEqual(loop.observations, 1)
            self.assertEqual(value.snapshot()["updates"], 1)
            kinds = [item["kind"] for item in store.list_agent_events()]
            self.assertIn("failure.attributed", kinds)
            self.assertIn("learning.updated", kinds)
            store.close()


class PlanRuntimeLearningTests(unittest.TestCase):
    def test_plan_run_is_evented_and_learned(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "runtime.sqlite3"
            store = EventStore(path)
            value = ValueModel(path)
            learning = LearningLoop(store, value)
            service = PlanService(
                store=PlanStore(path), learner=learning, events=store)
            plan = TaskPlan("p", "echo", [
                PlanNode("n", "echo", capability="echo")])

            def execute(node, context):
                return {"ok": True, "output": "ok"}

            run = service.run(plan, execute)
            self.assertEqual(run.status.value, "succeeded")
            self.assertEqual(value.snapshot()["updates"], 1)
            kinds = [item["kind"] for item in store.list_agent_events()]
            self.assertIn("plan.started", kinds)
            self.assertIn("node.started", kinds)
            self.assertIn("node.finished", kinds)
            self.assertIn("plan.finished", kinds)
            self.assertIn("learning.updated", kinds)
            self.assertGreaterEqual(store.count_agent_events(), 5)
            store.close()

    def test_value_model_changes_critic_score(self):
        class Model:
            def predict(self, plan):
                return 0.95

        critic = PlanCritic()
        plan = TaskPlan("p", "g", [PlanNode("n", "g", capability="echo")])
        plain = critic.score(plan)
        learned = critic.score(plan, value_model=Model())
        self.assertGreater(learned.total, plain.total)
        self.assertGreater(learned.value, 0.9)


if __name__ == "__main__":
    unittest.main()
