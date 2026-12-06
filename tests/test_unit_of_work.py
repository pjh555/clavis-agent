from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from aif.execution_state import ExecutionState
from aif.planning import (NodeStatus, PlanNode, PlanRun, PlanStatus, PlanStore,
                          TaskPlan)
from aif.protocol import ActionPlan, ActionStep, StepStatus, Task, TaskStatus
from aif.unit_of_work import AgentUnitOfWork


class UnitOfWorkTests(unittest.TestCase):
    def test_shared_transaction_rolls_back_on_error(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "aif.sqlite3"
            from aif.sqlite_store import transaction
            with transaction(path) as db:
                db.execute("CREATE TABLE t (id TEXT PRIMARY KEY)")
            with self.assertRaises(RuntimeError):
                with transaction(path) as db:
                    db.execute("INSERT INTO t(id) VALUES('one')")
                    raise RuntimeError("boom")
            with transaction(path) as db:
                rows = db.execute("SELECT COUNT(*) FROM t").fetchone()
            self.assertEqual(rows[0], 0)

    def test_finalize_task_writes_task_steps_and_event(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "aif.sqlite3"
            from aif.events import EventStore
            store = EventStore(path)
            task = Task(task_id="t1", session_id="s", goal="g",
                        status=TaskStatus.RUNNING)
            task.plan = ActionPlan(steps=[
                ActionStep(step_id="a", capability="echo",
                           status=StepStatus.SUCCEEDED, result={"ok": True})])
            task.result = {"reply": "done"}
            store.create_task(task)
            task.status = TaskStatus.SUCCEEDED
            uow = AgentUnitOfWork(path)
            self.assertTrue(uow.finalize_task(task))
            row = store.get_task("t1")
            self.assertEqual(row["status"], "succeeded")
            events = store.list_agent_events(task_id="t1")
            self.assertTrue(any(item["kind"] == "task.updated" for item in events))
            store.close()

    def test_approval_cancel_and_checkpoint_are_transactional(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "aif.sqlite3"
            from aif.events import EventStore
            from aif.planning import PlanNode, PlanRun, PlanStatus, TaskPlan
            store = EventStore(path)
            task = Task(task_id="t1", session_id="s", goal="approve",
                        status=TaskStatus.RUNNING)
            step = ActionStep(step_id="a", capability="act",
                              requires_confirmation=True)
            task.plan = ActionPlan(steps=[step])
            store.create_task(task)
            step.status = StepStatus.RUNNING
            store.save_step("t1", step)
            uow = AgentUnitOfWork(path)
            proof = {"id": "approval_1", "binding": {"step_id": "a"}}
            self.assertTrue(uow.save_approval(task, step, proof))
            row = store.get_task("t1")
            self.assertEqual(row["status"], "waiting_confirmation")
            self.assertEqual(row["meta"]["approval"]["id"], "approval_1")
            self.assertEqual(row["steps"][0]["status"], "pending")
            self.assertTrue(any(event["kind"] == "task.approval_requested"
                                for event in store.list_agent_events(task_id="t1")))
            self.assertTrue(uow.cancel_task("t1"))
            self.assertEqual(store.get_task("t1")["status"], "cancelled")

            plan = TaskPlan("p1", "goal", [
                PlanNode("a", "step", capability="echo")], task_id="t1")
            plan.nodes[0].status = NodeStatus.DONE
            run = PlanRun(plan=plan, status=PlanStatus.RUNNING,
                          started_at=1.0)
            self.assertTrue(uow.save_plan(run))
            self.assertIsNotNone(PlanStore(path).load("p1"))
            self.assertEqual(ExecutionState(path).recent(task_id="t1"), [])
            store.close()

    def test_finalize_task_does_not_overwrite_cancellation(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "aif.sqlite3"
            from aif.events import EventStore
            store = EventStore(path)
            task = Task(task_id="t1", session_id="s", goal="g",
                        status=TaskStatus.RUNNING)
            store.create_task(task)
            self.assertTrue(store.update_task("t1", status=TaskStatus.CANCELLED))
            task.status = TaskStatus.SUCCEEDED
            uow = AgentUnitOfWork(path)
            self.assertFalse(uow.finalize_task(task))
            self.assertEqual(store.get_task("t1")["status"], "cancelled")
            store.close()

    def test_finalize_task_links_artifacts_operations_and_run(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "aif.sqlite3"
            from aif.artifacts import ArtifactStore
            from aif.events import EventStore
            from aif.execution_state import ExecutionState
            store = EventStore(path)
            artifacts = ArtifactStore(path)
            reference = artifacts.put({"large": "body"}, task_id="t1")
            task = Task(task_id="t1", session_id="s", goal="g",
                        status=TaskStatus.RUNNING)
            task.plan = ActionPlan(steps=[
                ActionStep(step_id="a", capability="echo",
                           status=StepStatus.SUCCEEDED,
                           result={"output": "ok", "meta": {
                               "operation_id": "op-1"}})])
            task.result = {"artifact_id": reference.id}
            store.create_task(task)
            task.status = TaskStatus.SUCCEEDED
            uow = AgentUnitOfWork(path)
            self.assertTrue(uow.finalize_task(task))
            refs = artifacts.refs(reference.id)
            self.assertEqual(refs[0]["owner_type"], "task")
            runs = ExecutionState(path).recent(task_id="t1")
            self.assertEqual(runs[0]["status"], "succeeded")
            self.assertEqual(artifacts.refs(reference.id)[0]["owner_id"], "t1")
            store.close()

    def test_retention_prunes_old_execution_events_and_traces(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "aif.sqlite3"
            from aif.events import EventStore
            from aif.observability import TraceStore
            from aif.sqlite_store import sqlite_connection
            store = EventStore(path)
            task = Task(task_id="t1", session_id="s", goal="g")
            store.create_task(task)
            state = ExecutionState(path)
            # Insert one old run directly; prune must remove it by age.
            with sqlite_connection(path) as db:
                db.execute(
                    "INSERT INTO execution_runs(run_id,task_id,plan_id,status,"
                    "plan_json,metrics_json,error,started_at,finished_at,"
                    "created_ts) VALUES(?,?,?,?,?,?,?,?,?,?)",
                    ("old", "t1", "p", "succeeded", "{}", "{}", "",
                     0, 0, 1.0))
                db.execute("UPDATE agent_events SET ts=1.0")
            traces = TraceStore(path)
            traces.record("tr", "sp", kind="test", name="old", start_ts=1.0)
            self.assertEqual(state.prune(max_age_days=1, max_count=0)["deleted"],
                             1)
            self.assertGreaterEqual(store.prune_agent_events(
                max_age_days=1, max_count=0)["deleted"], 1)
            self.assertEqual(traces.prune(max_age_days=1, max_count=0)["deleted"],
                             1)
            store.close()

    def test_finalize_plan_writes_projection_history_and_links(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "aif.sqlite3"
            from aif.artifacts import ArtifactStore
            uow = AgentUnitOfWork(path)
            artifacts = ArtifactStore(path)
            reference = artifacts.put({"body": "x"}, task_id="t1")
            node = PlanNode("a", "step", capability="echo")
            node.result = {"artifact_id": reference.id}
            node.metadata["operation_id"] = "op-plan-1"
            plan = TaskPlan("p1", "goal", [node], task_id="t1")
            run = PlanRun(plan=plan, status=PlanStatus.SUCCEEDED,
                          started_at=1.0, finished_at=2.0,
                          metrics={"nodes": 1})
            result = uow.finalize_plan(run)
            self.assertTrue(result["run_id"])
            self.assertIsNotNone(PlanStore(path).load("p1"))
            history = ExecutionState(path).recent(task_id="t1")
            self.assertEqual(history[0]["run_id"], result["run_id"])
            self.assertEqual(history[0]["status"], "succeeded")
            self.assertEqual(artifacts.refs(reference.id)[0]["owner_type"], "plan")
            run_row = ExecutionState(path).get(result["run_id"])
            self.assertIn("op-plan-1", run_row["metrics_json"])
            self.assertIn(reference.id, run_row["metrics_json"])
            summary = ExecutionState(path).summary()
            self.assertEqual(summary["total"], 1)
            self.assertEqual(summary["success_rate"], 1.0)
            self.assertEqual(summary["latency_ms"]["max"], 1000.0)
            replay = ExecutionState(path).replay(result["run_id"])
            self.assertIsNotNone(replay)
            self.assertTrue(replay["replayable"])
            fork = ExecutionState(path).fork_plan(result["run_id"])
            self.assertIsNotNone(fork)
            self.assertNotEqual(fork.plan_id, "p1")
            self.assertEqual(fork.metadata["forked_from"], result["run_id"])
            self.assertTrue(all(node.status == NodeStatus.PENDING
                                for node in fork.nodes))


if __name__ == "__main__":
    unittest.main()
