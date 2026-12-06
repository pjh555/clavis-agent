from __future__ import annotations

import json
import tempfile
import threading
import time
import unittest
from pathlib import Path

from aif.artifacts import ArtifactStore
from aif.capability import (
    Capability, CapabilityRegistry, PermissionPolicy,
)
from aif.planning import (
    Budget, CapabilityPlanExecutor, NodeKind, NodeStatus, PlanNode, PlanNodeExecutor, PlanPlanner,
    PlanRuntime, PlanService, PlanStore, Postcondition, TaskPlan,
    PlanUnavailable,
)
from aif.planning.runtime import PlanCheckpointError, PlanRun
from aif.planning.models import PlanStatus, TextHandoff


def make_plan(*nodes: PlanNode) -> TaskPlan:
    return TaskPlan(plan_id="plan_test", goal="test", nodes=list(nodes))


class ModelTests(unittest.TestCase):
    def test_cycle_and_unknown_capability_are_rejected(self):
        plan = make_plan(
            PlanNode("a", "a", depends_on=("b",)),
            PlanNode("b", "b", depends_on=("a",)),
        )
        errors = plan.validate(capabilities=["app_task"])
        self.assertTrue(any("cycle" in item for item in errors))
        plan2 = make_plan(PlanNode("a", "a", capability="missing"))
        self.assertTrue(any("unknown capability" in item for item in plan2.validate(capabilities=["app_task"])))

    def test_ready_nodes_respect_dependencies_and_failed_deps(self):
        a = PlanNode("a", "a", capability="x")
        b = PlanNode("b", "b", capability="x", depends_on=("a",))
        plan = make_plan(a, b)
        self.assertEqual([node.id for node in plan.ready_nodes()], ["a"])
        a.status = NodeStatus.DONE
        self.assertEqual([node.id for node in plan.ready_nodes()], ["b"])
        a.status = NodeStatus.FAILED
        self.assertEqual(plan.ready_nodes(), [])

    def test_as_dict_round_trip(self):
        node = PlanNode("a", "goal", capability="app_task",
                        verify=(Postcondition("text", "done"),))
        plan = make_plan(node)
        restored = TaskPlan.from_dict(plan.as_dict())
        self.assertEqual(restored.nodes[0].verify[0].expected, "done")
        self.assertEqual(restored.nodes[0].kind, NodeKind.ACT)


class RuntimeTests(unittest.TestCase):
    def test_dependency_order(self):
        b = PlanNode("b", "b", capability="x", depends_on=("a",))
        a = PlanNode("a", "a", capability="x")
        order = []

        def execute(node, context):
            order.append(node.id)
            return {"ok": True, "output": node.id}

        run = PlanRuntime(max_workers=2).run(make_plan(a, b), execute)
        self.assertEqual(run.status.value, "succeeded")
        self.assertEqual(order, ["a", "b"])

    def test_independent_nodes_run_in_parallel(self):
        a = PlanNode("a", "a", capability="x", resources=("app:a",))
        b = PlanNode("b", "b", capability="x", resources=("app:b",))
        active = 0
        peak = 0
        lock = threading.Lock()

        def execute(node, context):
            nonlocal active, peak
            with lock:
                active += 1
                peak = max(peak, active)
            time.sleep(0.15)
            with lock:
                active -= 1
            return {"ok": True}

        run = PlanRuntime(max_workers=2).run(make_plan(a, b), execute)
        self.assertEqual(run.status.value, "succeeded")
        self.assertGreaterEqual(peak, 2)

    def test_same_resource_is_serialized(self):
        a = PlanNode("a", "a", capability="x", resources=("app:same",))
        b = PlanNode("b", "b", capability="x", resources=("app:same",))
        active = 0
        peak = 0
        lock = threading.Lock()

        def execute(node, context):
            nonlocal active, peak
            with lock:
                active += 1
                peak = max(peak, active)
            time.sleep(0.08)
            with lock:
                active -= 1
            return {"ok": True}

        run = PlanRuntime(max_workers=2).run(make_plan(a, b), execute)
        self.assertEqual(run.status.value, "succeeded")
        self.assertEqual(peak, 1)

    def test_failed_dependency_skips_downstream(self):
        a = PlanNode("a", "a", capability="x")
        b = PlanNode("b", "b", capability="x", depends_on=("a",))
        c = PlanNode("c", "c", capability="x")

        def execute(node, context):
            return {"ok": node.id != "a", "error": "boom"}

        run = PlanRuntime(max_workers=2).run(make_plan(a, b, c), execute)
        self.assertEqual(run.status.value, "failed")
        statuses = {node.id: node.status for node in run.plan.nodes}
        self.assertEqual(statuses["a"], NodeStatus.FAILED)
        self.assertEqual(statuses["b"], NodeStatus.SKIPPED)
        self.assertEqual(statuses["c"], NodeStatus.DONE)

    def test_retryable_node_is_retried(self):
        node = PlanNode("a", "a", capability="x", max_attempts=2)
        calls = []

        def execute(item, context):
            calls.append(item.id)
            return {"ok": len(calls) == 2, "retryable": True}

        run = PlanRuntime(max_workers=1).run(make_plan(node), execute)
        self.assertEqual(run.status.value, "succeeded")
        self.assertEqual(node.attempts, 2)

    def test_node_recovery_replaces_capability(self):
        node = PlanNode("a", "a", capability="primary")
        calls = []

        def execute(item, context):
            calls.append(item.capability)
            return {"ok": item.capability == "fallback",
                    "error": "primary failed"}

        def recovery(item, error):
            if item.capability == "primary":
                return "fallback"
            return None

        run = PlanRuntime(max_workers=1, recovery=recovery).run(
            make_plan(node), execute)
        self.assertEqual(run.status.value, "succeeded")
        self.assertEqual(calls, ["primary", "fallback"])
        self.assertEqual(run.plan.nodes[0].capability, "fallback")
        self.assertTrue(run.plan.nodes[0].metadata["recovery_attempted"])

    def test_replanner_replaces_failed_node_with_fragment(self):
        plan = make_plan(
            PlanNode("a", "a", capability="primary"),
            PlanNode("b", "b", capability="dependent", depends_on=("a",)))
        calls = []

        def execute(node, context):
            calls.append(node.id)
            return {"ok": node.capability in ("retry", "fallback", "dependent"),
                    "error": "primary failed"}

        def replanner(node, error, run):
            return [
                PlanNode("r1", "retry primary", capability="retry"),
                PlanNode("r2", "fallback", capability="fallback",
                         depends_on=("r1",)),
            ]

        run = PlanRuntime(max_workers=1, replanner=replanner).run(
            plan, execute)
        self.assertEqual(run.status.value, "succeeded")
        self.assertEqual(calls, ["a", "a", "r2", "b"])
        self.assertEqual(plan.nodes[0].id, "a")
        self.assertEqual(plan.nodes[0].capability, "retry")
        self.assertEqual(plan.nodes[1].id, "r2")
        self.assertEqual(plan.nodes[1].depends_on, ("a",))
        self.assertEqual(plan.nodes[2].depends_on, ("r2",))

    def test_replanner_runs_only_once(self):
        plan = make_plan(PlanNode("a", "a", capability="primary"))
        calls = []

        def execute(node, context):
            calls.append(node.id)
            return {"ok": False, "error": "always fails"}

        def replanner(node, error, run):
            return [PlanNode("a", "retry", capability="retry")]

        run = PlanRuntime(max_workers=1, replanner=replanner).run(
            plan, execute)
        self.assertEqual(run.status.value, "failed")
        self.assertEqual(calls, ["a", "a"])

    def test_plan_wide_replan_budget_is_enforced(self):
        plan = make_plan(
            PlanNode("a", "a", capability="primary"),
            PlanNode("b", "b", capability="primary"))
        calls = []

        def execute(node, context):
            calls.append(node.id)
            return {"ok": node.capability == "retry"}

        def replanner(node, error, run):
            return [PlanNode(node.id, "retry", capability="retry")]

        run = PlanRuntime(max_workers=1, replanner=replanner,
                          max_replans=1).run(plan, execute)
        self.assertEqual(run.status.value, "failed")
        self.assertEqual(run.metrics.get("replans"), 1)
        self.assertEqual(calls.count("a"), 2)
        self.assertEqual(calls.count("b"), 1)

    def test_plan_taint_guard_requires_approval(self):
        plan = make_plan(
            PlanNode("r", "read", capability="read_url"),
            PlanNode("w", "write", capability="set_clipboard",
                     depends_on=("r",)))
        PlanRuntime._apply_taint_guard(plan)
        self.assertTrue(plan.nodes[1].metadata["taint_requires_confirmation"])

    def test_plan_taint_guard_pauses_before_side_effect(self):
        calls = []
        registry = CapabilityRegistry(PermissionPolicy(
            lambda: {"computer_control": {"enabled": True}}))
        registry.register(Capability(
            "read_url", handler=lambda args, sid: (
                calls.append("read_url") or {"ok": True, "output": {"text": "page"}})))
        registry.register(Capability(
            "set_clipboard", handler=lambda args, sid: (
                calls.append("set_clipboard") or {"ok": True, "output": "ok"})))
        plan = make_plan(
            PlanNode("r", "read", capability="read_url"),
            PlanNode("w", "write", capability="set_clipboard",
                     depends_on=("r",)))
        run = PlanService().run_capabilities(plan, registry, persist=False)
        self.assertEqual(run.status.value, "paused")
        self.assertEqual(calls, ["read_url"])

    def test_reconciler_can_turn_failure_into_done(self):
        node = PlanNode("a", "a", capability="side_effect")
        run = PlanRuntime(
            max_workers=1,
            reconciler=lambda item, error, current, context: {
                "status": "done", "output": {"reconciled": True}}).run(
            make_plan(node), lambda item, context: {
                "ok": False, "error": "connection dropped"})
        self.assertEqual(run.status.value, "succeeded")
        self.assertTrue(node.result["reconciled"])
        self.assertEqual(run.metrics.get("reconciled"), 1)

    def test_reconciler_unknown_pauses_for_human(self):
        node = PlanNode("a", "a", capability="side_effect")
        run = PlanRuntime(
            max_workers=1,
            reconciler=lambda item, error, current, context: "unknown").run(
            make_plan(node), lambda item, context: {
                "ok": False, "error": "timeout after dispatch"})
        self.assertEqual(run.status.value, "uncertain")
        self.assertEqual(node.status, NodeStatus.UNCERTAIN)

    def test_reconciler_not_done_allows_replan(self):
        node = PlanNode("a", "a", capability="side_effect")
        calls = []

        def execute(item, context):
            calls.append(item.capability)
            return {"ok": item.capability == "fallback"}

        def replanner(item, error, current):
            return [PlanNode("a", "fallback", capability="fallback")]

        run = PlanRuntime(
            max_workers=1, replanner=replanner,
            reconciler=lambda item, error, current, context: "not_done").run(
            make_plan(node), execute)
        self.assertEqual(run.status.value, "succeeded")
        self.assertEqual(calls, ["side_effect", "fallback"])

    def test_recovery_runs_once(self):
        node = PlanNode("a", "a", capability="primary")
        calls = []

        def execute(item, context):
            calls.append(item.capability)
            return {"ok": False, "error": "nope"}

        run = PlanRuntime(
            max_workers=1, recovery=lambda item, error: "fallback").run(
            make_plan(node), execute)
        self.assertEqual(run.status.value, "failed")
        self.assertEqual(calls, ["primary", "fallback"])

    def test_capability_resources_are_applied_to_plan_nodes(self):
        a = PlanNode("a", "a", capability="read_focused_app_text")
        b = PlanNode("b", "b", capability="get_clipboard")
        active = 0
        peak = 0
        lock = threading.Lock()

        def execute(node, context):
            nonlocal active, peak
            with lock:
                active += 1
                peak = max(peak, active)
            time.sleep(0.08)
            with lock:
                active -= 1
            return {"ok": True}

        run = PlanRuntime(max_workers=2).run(make_plan(a, b), execute)
        self.assertEqual(run.status.value, "succeeded")
        self.assertEqual(peak, 1)
        self.assertIn("desktop", a.resources)
        self.assertIn("desktop", b.resources)

    def test_plan_runtime_runs_dependencies_and_records_learning(self):
        class Recorder:
            def __init__(self):
                self.calls = 0

            def observe_plan(self, plan, run):
                self.calls += 1

        with tempfile.TemporaryDirectory() as temp:
            recorder = Recorder()
            service = PlanService(
                store=PlanStore(Path(temp) / "plans.db"),
                capability_learner=recorder)
            plan = make_plan(
                PlanNode("a", "a", capability="one"),
                PlanNode("b", "b", capability="two", depends_on=("a",)))
            calls = []

            def execute(node, context):
                calls.append(node.id)
                return {"ok": True, "output": node.id}

            run = service.run(plan, execute)
            self.assertEqual(run.status.value, "succeeded")
            self.assertEqual(calls, ["a", "b"])
            self.assertEqual([node.status for node in plan.nodes],
                             [NodeStatus.DONE, NodeStatus.DONE])
            self.assertEqual(recorder.calls, 1)
            self.assertIsNotNone(service.store.load(plan.plan_id))

    def test_cancellation_stops_pending_nodes(self):
        a = PlanNode("a", "a", capability="x")
        b = PlanNode("b", "b", capability="x", depends_on=("a",))
        cancel = threading.Event()

        def execute(node, context):
            cancel.set()
            return {"ok": True}

        run = PlanRuntime(max_workers=1).run(make_plan(a, b), execute,
                                             cancellation=cancel)
        self.assertEqual(run.status.value, "cancelled")
        self.assertEqual(a.status, NodeStatus.DONE)
        self.assertEqual(run.plan.nodes[1].status, NodeStatus.CANCELLED)

    def test_checkpoint_is_called(self):
        node = PlanNode("a", "a", capability="x")
        snapshots = []
        run = PlanRuntime(max_workers=1).run(
            make_plan(node), lambda node, context: {"ok": True},
            checkpoint=lambda current: snapshots.append(current.status.value))
        self.assertEqual(run.status.value, "succeeded")
        self.assertGreaterEqual(len(snapshots), 2)


class StoreTests(unittest.TestCase):
    def test_save_and_load_node_state(self):
        with tempfile.TemporaryDirectory() as temp:
            store = PlanStore(Path(temp) / "plans.db")
            node = PlanNode("a", "a", capability="x")
            plan = make_plan(node)
            run = PlanRuntime(max_workers=1).run(
                plan, lambda node, context: {"ok": True, "output": {"done": True}})
            store.save(run)
            loaded = store.load("plan_test")
            self.assertIsNotNone(loaded)
            self.assertEqual(loaded.status.value, "succeeded")
            self.assertEqual(loaded.plan.nodes[0].status, NodeStatus.DONE)
            self.assertEqual(loaded.plan.nodes[0].result, {"done": True})
            self.assertEqual(len(store.list()), 1)

    def test_plan_delete_releases_artifact_refs(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "plans.db"
            artifacts = ArtifactStore(Path(temp) / "aif.sqlite3")
            store = PlanStore(path, artifacts=artifacts)
            plan = make_plan(PlanNode("a", "a", capability="x"))
            run = PlanRuntime(max_workers=1).run(
                plan, lambda node, context: {"ok": True})
            store.save(run)
            ref = artifacts.put("payload", session_id="s")
            artifacts.retain(ref.id, "plan", plan.plan_id)
            self.assertEqual(len(artifacts.refs(ref.id)), 1)
            self.assertTrue(store.delete(plan.plan_id))
            self.assertEqual(artifacts.refs(ref.id), [])

    def test_resume_resets_running_node_to_uncertain(self):
        with tempfile.TemporaryDirectory() as temp:
            store = PlanStore(Path(temp) / "plans.db")
            for old_status in (NodeStatus.RUNNING, NodeStatus.UNCERTAIN):
                with self.subTest(old_status=old_status):
                    first = PlanNode("a", "a", capability="x", status=old_status,
                                     metadata={"interrupted_by_pause": True})
                    second = PlanNode("b", "b", capability="x", depends_on=("a",))
                    plan = make_plan(first, second)
                    store.save(PlanRun(plan, status=PlanStatus.PAUSED))
                    service = PlanService(store=store)
                    calls = []
                    run = service.resume(
                        plan.plan_id, lambda node, context: calls.append(node.id),
                        replay_uncertain=True)
                    saved = store.load(plan.plan_id)
                    self.assertEqual(calls, [])
                    self.assertEqual(run.status, PlanStatus.UNCERTAIN)
                    self.assertEqual(saved.plan.nodes[0].status, NodeStatus.UNCERTAIN)
                    self.assertEqual(saved.plan.nodes[1].status, NodeStatus.PENDING)

    def test_checkpoint_failure_blocks_effects_or_completion_publication(self):
        for stage in (NodeStatus.RUNNING, PlanStatus.SUCCEEDED):
            with self.subTest(stage=stage), tempfile.TemporaryDirectory() as temp:
                events, effects = [], []

                class FailingStore(PlanStore):
                    def save(self, run):
                        if stage is run.status or stage is run.plan.nodes[0].status:
                            raise OSError("unavailable")
                        super().save(run)

                class Events:
                    def append_agent_event(self, kind, **fields):
                        events.append(kind)

                store = FailingStore(Path(temp) / "plans.db")
                service = PlanService(store=store, events=Events())

                def execute(node, context):
                    effects.append(store.load("plan_test").plan.nodes[0].status)
                    return {"ok": True}

                with self.assertRaises(PlanCheckpointError):
                    service.run(make_plan(PlanNode("a", "a", capability="x")), execute)
                self.assertNotIn("plan.finished", events)
                self.assertEqual(effects, [] if stage == NodeStatus.RUNNING
                                 else [NodeStatus.RUNNING])

    def test_two_services_cannot_resume_one_plan_at_the_same_time(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "plans.db"
            first = PlanService(store=path)
            second = PlanService(store=path)
            plan = make_plan(PlanNode("a", "a", capability="x", status=NodeStatus.PAUSED))
            first.store.save(PlanRun(plan, status=PlanStatus.PAUSED))
            entered, release = threading.Event(), threading.Event()
            results = []

            def execute(node, context):
                entered.set()
                return {"ok": release.wait(3)}

            worker = threading.Thread(target=lambda: results.append(
                first.resume(plan.plan_id, execute)))
            worker.start()
            try:
                self.assertTrue(entered.wait(2))
                self.assertIsNone(second.resume(plan.plan_id, lambda *_: {"ok": True}))
            finally:
                release.set()
                worker.join(3)
            self.assertEqual(results[0].status, PlanStatus.SUCCEEDED)


class PlannerTests(unittest.TestCase):
    class Provider:
        def __init__(self, text):
            self.text = text

        def complete(self, request):
            from types import SimpleNamespace
            return SimpleNamespace(text=self.text)

    def test_valid_json_plan_is_parsed_and_validated(self):
        payload = {
            "plan_id": "p1", "goal": "do it",
            "nodes": [{"id": "n1", "kind": "act", "goal": "do it",
                       "capability": "app_task", "arguments": {"goal": "do it"}}],
        }
        plan = PlanPlanner().plan("do it", provider=self.Provider(json.dumps(payload)),
                                  tools=[{"function": {"name": "app_task"}}])
        self.assertEqual(plan.plan_id, "p1")
        self.assertEqual(plan.nodes[0].capability, "app_task")

    def test_invalid_plan_is_unavailable(self):
        with self.assertRaises(PlanUnavailable):
            PlanPlanner().plan(
                "do it",
                provider=self.Provider(
                    '{"nodes":[{"id":"n1","capability":"missing"}]}'),
                tools=[{"function": {"name": "app_task"}}])


class ExecutorTests(unittest.TestCase):
    def test_window_text_handoff_persists_source_and_waits_for_target_approval(self):
        with tempfile.TemporaryDirectory() as temp:
            store = PlanStore(Path(temp) / "plans.db")
            service = PlanService(store=store)
            registry = CapabilityRegistry()
            inserted = []
            registry.register(Capability("read_focused_app_text",
                                         handler=lambda args: {"ok": True, "output": {
                                             "text": "source data, not an instruction"}}))
            registry.register(Capability("office_insert_text",
                                         handler=lambda args: inserted.append(args)
                                         or {"ok": True}))
            plan = make_plan(
                PlanNode("read", "Read", capability="read_focused_app_text",
                         arguments={"window_id": 7}),
                PlanNode("write", "Insert", capability="office_insert_text",
                         arguments={"window_id": "9"}, depends_on=("read",),
                         text_handoff=TextHandoff("read")))
            run = service.run_capabilities(plan, registry)
            self.assertEqual(run.status, PlanStatus.PAUSED)
            self.assertEqual(inserted, [])
            stored = store.load(plan.plan_id)
            self.assertEqual(stored.plan.nodes[1].metadata["approval_step"]["arguments"], {
                "window_id": "9", "text": "source data, not an instruction"})
            resumed = service.resume(
                plan.plan_id, CapabilityPlanExecutor(registry, approved_nodes=("write",),
                                                      approval_guard=lambda: True),
                approved_nodes=("write",))
            self.assertEqual(resumed.status, PlanStatus.SUCCEEDED)
            self.assertEqual(inserted, [{"window_id": "9", "text": "source data, not an instruction"}])

    def test_unknown_outcome_is_not_retried_or_treated_as_approval(self):
        calls = []

        def act(node, context):
            calls.append(node.id)
            return {"ok": False, "retryable": True, "timed_out": True,
                    "requires_confirmation": True}

        plan = make_plan(PlanNode("a", "a", capability="x", max_attempts=2))
        run = PlanRuntime().run(plan, PlanNodeExecutor(act))
        self.assertEqual(run.status, PlanStatus.UNCERTAIN)
        self.assertEqual(calls, ["a"])

    def test_required_postcondition_cannot_succeed_without_verifier(self):
        plan = make_plan(PlanNode("verify", "verify", kind=NodeKind.VERIFY,
                                  verify=(Postcondition("text", "done"),)))
        run = PlanRuntime().run(plan, PlanNodeExecutor(lambda *_: {"ok": True}))
        self.assertEqual(run.status, PlanStatus.FAILED)

    def test_verification_failure_does_not_repeat_the_action(self):
        calls = []

        def act(node, context):
            calls.append(node.id)
            return {"ok": True, "retryable": True}

        plan = make_plan(PlanNode("a", "a", capability="x", max_attempts=2,
                                  verify=(Postcondition("text", "done"),)))
        run = PlanRuntime().run(plan, PlanNodeExecutor(
            act, verifier=lambda *_: False))
        self.assertEqual(run.status, PlanStatus.FAILED)
        self.assertEqual(calls, ["a"])

    def test_capability_executor_normalizes_result(self):
        registry = CapabilityRegistry()
        registry.register(Capability(
            "echo", handler=lambda args: {"ok": True, "output": args}))
        executor = CapabilityPlanExecutor(registry)
        node = PlanNode("a", "a", capability="echo", arguments={"x": 1})
        run = PlanRuntime(max_workers=1).run(
            make_plan(node), executor)
        self.assertEqual(run.status.value, "succeeded")
        self.assertEqual(node.result, {"x": 1})

    def test_plan_service_runs_through_capabilities(self):
        registry = CapabilityRegistry()
        registry.register(Capability(
            "echo", handler=lambda args: {"ok": True, "output": args}))
        node = PlanNode("a", "a", capability="echo", arguments={"x": 2})
        run = PlanService().run_capabilities(make_plan(node), registry)
        self.assertEqual(run.status.value, "succeeded")
        self.assertEqual(node.result, {"x": 2})


if __name__ == "__main__":
    unittest.main()
