import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import unittest

from aif.approval import TaskApprovals
from aif.capability import Capability, CapabilityRegistry, PermissionPolicy
from aif.planning.action_runtime import ActionPlanRuntime as TaskRuntime
from aif.events import EventStore
from aif.operations import OperationJournal
from aif.protocol import (
    ActionPlan, ActionStep, RiskLevel, StepStatus, Task, TaskStatus,
)


class CapabilityTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = EventStore(self.temp.name + "/events.db")
        self.config = {
            "computer_control": {
                "enabled": True, "allow_shell": False, "allow_windows": True,
                "allow_audio": True,
            }
        }
        self.shell_allowed = {
            "computer_control": {
                "enabled": True, "allow_shell": True, "allow_windows": True,
                "allow_audio": True,
            }
        }

    def tearDown(self):
        self.store.close()
        self.temp.cleanup()

    def test_permission_denied(self):
        registry = CapabilityRegistry(PermissionPolicy(lambda: self.config), self.store)
        registry.register(Capability("run_shell", risk=RiskLevel.HIGH,
                                     handler=lambda args, sid: {"ok": True}))
        result = registry.execute("run_shell", {"command": "id"})
        self.assertFalse(result.ok)
        self.assertIn("allow_shell", result.error)
        audits = self.store._conn.execute("SELECT COUNT(*) FROM audit").fetchone()[0]
        self.assertEqual(audits, 1)

    def test_confirmation_required_then_confirmed(self):
        registry = CapabilityRegistry(PermissionPolicy(lambda: self.shell_allowed), self.store)
        calls = []
        registry.register(Capability("run_shell", risk=RiskLevel.HIGH,
                                     handler=lambda args, sid: calls.append(args) or {"ok": True}))
        pending = registry.execute("run_shell", {"command": "id"})
        self.assertTrue(pending.requires_confirmation)
        self.assertFalse(calls)
        done = registry.execute("run_shell", {"command": "id"}, confirmed=True)
        self.assertTrue(done.ok)
        self.assertEqual(len(calls), 1)

    def test_audit_redacts_secret_arguments(self):
        registry = CapabilityRegistry(PermissionPolicy(lambda: self.config), self.store)
        registry.register(Capability(
            "demo", risk=RiskLevel.LOW,
            handler=lambda args, sid: {"ok": True}))
        result = registry.execute(
            "demo", {"api_key": "sk-abcdefghijklmnop1234",
                     "command": "export TOKEN=secret-value"})
        self.assertTrue(result.ok)
        row = self.store._conn.execute(
            "SELECT detail FROM audit ORDER BY id DESC LIMIT 1").fetchone()
        detail = row["detail"]
        self.assertNotIn("sk-abcdefghijklmnop1234", detail)
        self.assertNotIn("secret-value", detail)
        self.assertIn("[REDACTED]", detail)

    def test_handler_timeout_returns_quickly(self):
        registry = CapabilityRegistry(PermissionPolicy(lambda: self.config), self.store)
        registry.register(Capability(
            "web_search", timeout_seconds=0.2,
            handler=lambda args, sid: time.sleep(1.5) or {"ok": True}))
        started = time.time()
        result = registry.execute("web_search", {"query": "x"})
        elapsed = time.time() - started
        self.assertFalse(result.ok)
        self.assertTrue(result.timed_out)
        self.assertLess(elapsed, 1.0)
        self.assertIn("超时", result.error)
        self.assertTrue(result.to_dict()["timed_out"])

    def test_timeout_concurrency_limit(self):
        from aif.workers import WorkerPool

        registry = CapabilityRegistry(PermissionPolicy(lambda: self.config), self.store,
                                      workers=WorkerPool(limit=1))
        registry.register(Capability(
            "slow", timeout_seconds=0.1,
            handler=lambda args, sid: time.sleep(1.0) or {"ok": True}))
        first = registry.execute("slow", {})
        self.assertTrue(first.timed_out)
        second = registry.execute("slow", {})
        self.assertFalse(second.ok)
        self.assertIn("并发", second.error)
        time.sleep(1.1)
        self.assertEqual(registry.timeout_stats()["active"], 0)
        self.assertGreaterEqual(registry.timeout_stats()["total"], 1)

    def test_shutdown_workers_joins_timeout_threads(self):
        registry = CapabilityRegistry(PermissionPolicy(lambda: self.config), self.store)
        registry.register(Capability(
            "slow", timeout_seconds=0.1,
            handler=lambda args, sid: time.sleep(0.5) or {"ok": True}))
        registry.execute("slow", {})
        self.assertEqual(registry.timeout_stats()["active"], 1)
        report = registry.shutdown_workers(timeout=1.5)
        self.assertEqual(report["active"], 0)
        self.assertGreaterEqual(report["joined"], 1)

    def test_idempotency_cache(self):
        registry = CapabilityRegistry(PermissionPolicy(lambda: self.config), self.store)
        calls = []
        registry.register(Capability("web_search", idempotent=True,
                                     handler=lambda args, sid: calls.append(args) or
                                     {"ok": True, "output": {"n": len(calls)}}))
        first = registry.execute("web_search", {"query": "x"})
        second = registry.execute("web_search", {"query": "x"})
        self.assertTrue(first.ok and second.ok)
        self.assertTrue(second.cached)
        self.assertEqual(len(calls), 1)

    def test_task_execution_and_resume(self):
        registry = CapabilityRegistry(PermissionPolicy(lambda: self.shell_allowed), self.store)
        registry.register(Capability("open_app", risk=RiskLevel.LOW,
                                     handler=lambda args, sid: {"ok": True,
                                                                "output": {"app": args["name"]}}))
        registry.register(Capability("run_shell", risk=RiskLevel.HIGH,
                                     handler=lambda args, sid: {"ok": True}))
        runtime = TaskRuntime(self.store, registry)
        task = Task(session_id="s", goal="test", status=TaskStatus.CREATED)
        plan = ActionPlan(task_id=task.task_id, goal="test", steps=[
            ActionStep(step_id="a", capability="open_app", arguments={"name": "kitty"}),
            ActionStep(step_id="b", capability="run_shell", arguments={"command": "id"},
                       risk=RiskLevel.HIGH, depends_on=["a"]),
        ])
        result = runtime.execute_plan(task, plan)
        self.assertEqual(result.status, TaskStatus.WAITING_CONFIRMATION)
        self.assertEqual(result.plan.steps[0].status, StepStatus.SUCCEEDED)
        resumed = runtime.resume(task.task_id, confirmed=True,
                                 approval_id=result.meta["approval"]["id"])
        self.assertEqual(resumed.status, TaskStatus.SUCCEEDED)
        stored = self.store.get_task(task.task_id)
        self.assertEqual(stored["status"], "succeeded")

    def test_step_arguments_resolve_from_earlier_results(self):
        registry = CapabilityRegistry(PermissionPolicy(lambda: self.shell_allowed), self.store)
        calls = []

        def handler(args, sid):
            calls.append(args)
            return {"ok": True, "output": [{"url": "https://example.com/guide"}]}

        registry.register(Capability("web_search", handler=handler))
        registry.register(Capability("open_url", handler=handler))
        runtime = TaskRuntime(self.store, registry)
        task = Task(session_id="s", goal="test")
        plan = ActionPlan(task_id=task.task_id, goal="test", steps=[
            ActionStep(step_id="search", capability="web_search", arguments={"query": "x"}),
            ActionStep(step_id="open", capability="open_url",
                       arguments={"url": "{search.0.url}"}, depends_on=["search"]),
        ])
        result = runtime.execute_plan(task, plan)
        self.assertEqual(result.status, TaskStatus.SUCCEEDED)
        self.assertEqual(calls[1]["url"], "https://example.com/guide")

    def test_simple_direct_plan_uses_plan_runtime(self):
        registry = CapabilityRegistry(PermissionPolicy(lambda: self.config),
                                      self.store)
        registry.register(Capability("echo", handler=lambda args, sid: {
            "ok": True, "output": args}))
        runtime = TaskRuntime(self.store, registry)
        task = Task(session_id="s", goal="echo")
        result = runtime.execute_plan(task, ActionPlan(steps=[
            ActionStep(step_id="a", capability="echo", arguments={"x": 1})]))
        self.assertEqual(result.status, TaskStatus.SUCCEEDED)
        self.assertEqual(result.meta["execution_engine"], "plan_runtime")
        self.assertEqual(result.plan.steps[0].result["output"], {"x": 1})

    def test_side_effect_direct_plan_uses_plan_runtime(self):
        calls = []
        registry = CapabilityRegistry(store=self.store)
        registry.register(Capability("act", side_effect=True,
                                     handler=lambda args: calls.append("act") or {
                                         "ok": True, "output": "done"}))
        registry.register(Capability("after", side_effect=True,
                                     handler=lambda args: calls.append("after")))
        runtime = TaskRuntime(self.store, registry)
        task = Task(session_id="s", goal="act")
        result = runtime.execute_plan(task, ActionPlan(steps=[
            ActionStep(step_id="a", capability="act"),
            ActionStep(step_id="b", capability="after")]))
        self.assertEqual(result.status, TaskStatus.SUCCEEDED)
        self.assertEqual(calls, ["act", "after"])
        self.assertEqual(result.meta["execution_engine"], "plan_runtime")

    def test_direct_plan_stops_after_failure(self):
        calls = []
        registry = CapabilityRegistry(store=self.store)
        registry.register(Capability("bad", side_effect=True,
                                     handler=lambda args: calls.append("bad") or {
                                         "ok": False, "error": "boom"}))
        registry.register(Capability("after", side_effect=True,
                                     handler=lambda args: calls.append("after")))
        runtime = TaskRuntime(self.store, registry)
        task = Task(session_id="s", goal="fail")
        result = runtime.execute_plan(task, ActionPlan(steps=[
            ActionStep(step_id="a", capability="bad"),
            ActionStep(step_id="b", capability="after")]))
        self.assertEqual(result.status, TaskStatus.FAILED)
        self.assertEqual(calls, ["bad"])
        self.assertEqual(result.plan.steps[0].status, StepStatus.FAILED)
        self.assertEqual(result.plan.steps[1].status, StepStatus.PENDING)

    def test_observer_and_verifier_retry(self):
        registry = CapabilityRegistry(PermissionPolicy(lambda: self.shell_allowed), self.store)
        attempts = []
        registry.register(Capability("act", handler=lambda args, sid:
                                     {"ok": True, "output": len(attempts) or 1}))
        runtime = TaskRuntime(self.store, registry)
        task = Task(session_id="s", goal="test")
        plan = ActionPlan(task_id=task.task_id, goal="test", steps=[
            ActionStep(step_id="a", capability="act", arguments={}),
        ])

        def execute(step, result, observation):
            attempts.append(observation)
            return len(attempts) >= 2

        result = runtime.execute_plan(
            task, plan, observer=lambda: {"source": "a11y"},
            verifier=execute, retries=1)
        self.assertEqual(result.status, TaskStatus.SUCCEEDED)
        self.assertEqual(len(attempts), 2)
        self.assertEqual(result.plan.steps[0].attempts, 1)

    def test_failed_verification_does_not_repeat_the_action(self):
        calls = []
        registry = CapabilityRegistry()
        registry.register(Capability("act", side_effect=True,
                                     handler=lambda args: calls.append(args)))
        runtime = TaskRuntime(self.store, registry)
        task = Task(session_id="s", goal="verified action")
        result = runtime.execute_plan(
            task, ActionPlan(steps=[ActionStep(capability="act")]),
            observer=lambda: {"changed": False},
            verifier=lambda _step, _result, state: state["changed"], retries=2)
        self.assertEqual(result.status, TaskStatus.FAILED)
        self.assertEqual(len(calls), 1)

    def test_waiting_task_is_claimed_once_and_cancellation_is_terminal(self):
        entered, release = threading.Event(), threading.Event()
        calls = []

        def act(args):
            calls.append(args)
            entered.set()
            release.wait(2)
            return {"ok": True}

        registry = CapabilityRegistry()
        registry.register(Capability("act", handler=act))
        runtime = TaskRuntime(self.store, registry)
        task = Task(session_id="s", goal="approve")
        plan = ActionPlan(steps=[
            ActionStep(capability="act", requires_confirmation=True),
            ActionStep(capability="act")])
        waiting = runtime.execute_plan(task, plan)
        self.assertEqual(waiting.status, TaskStatus.WAITING_CONFIRMATION)
        approval_id = waiting.meta["approval"]["id"]
        outcomes = []
        worker = threading.Thread(target=lambda: outcomes.append(
            runtime.resume(task.task_id, confirmed=True, approval_id=approval_id)))
        worker.start()
        try:
            self.assertTrue(entered.wait(1))
            self.assertEqual(runtime.resume(task.task_id, confirmed=True).status,
                             TaskStatus.RUNNING)
            self.assertTrue(runtime.cancel(task.task_id))
        finally:
            release.set()
            worker.join(2)
        self.assertEqual(outcomes[0].status, TaskStatus.CANCELLED)
        self.assertEqual(runtime.resume(task.task_id, confirmed=True).status,
                         TaskStatus.CANCELLED)
        self.assertEqual(len(calls), 1)

    def test_approval_is_single_step_and_invalid_for_new_target_or_expiry(self):
        clock = [100.0]
        target = [{"window_id": "original"}]
        calls = []
        registry = CapabilityRegistry()
        registry.register(Capability("act", handler=lambda args: calls.append(args)))
        runtime = TaskRuntime(
            self.store, registry, approvals=TaskApprovals(
                lambda _name, _args: target[0], clock=lambda: clock[0], ttl=10))
        task = Task(session_id="s", goal="approve")
        wait = runtime.execute_plan(task, ActionPlan(steps=[
            ActionStep(capability="act", arguments={"value": 1}, requires_confirmation=True),
            ActionStep(capability="act", arguments={"value": 2}, requires_confirmation=True),
        ]))
        first = wait.meta["approval"]["id"]
        self.assertEqual(runtime.resume(task.task_id, confirmed=True).status,
                         TaskStatus.WAITING_CONFIRMATION)
        target[0] = {"window_id": "different"}
        self.assertEqual(runtime.resume(task.task_id, confirmed=True, approval_id=first).status,
                         TaskStatus.WAITING_CONFIRMATION)
        self.assertEqual(calls, [])
        target[0] = {"window_id": "original"}
        second_wait = runtime.resume(task.task_id, confirmed=True, approval_id=first)
        second = second_wait.meta["approval"]["id"]
        self.assertNotEqual(first, second)
        self.assertEqual(runtime.resume(task.task_id, confirmed=True, approval_id=first).status,
                         TaskStatus.WAITING_CONFIRMATION)
        clock[0] = 110
        self.assertEqual(runtime.resume(task.task_id, confirmed=True, approval_id=second).status,
                         TaskStatus.WAITING_CONFIRMATION)
        self.assertEqual(calls, [{"value": 1}])

    def test_interrupted_plan_reconciles_receipt_without_repeating_effect(self):
        child = textwrap.dedent("""
            import os, sys
            from aif.capability import Capability, CapabilityRegistry
            from aif.planning.action_runtime import ActionPlanRuntime as TaskRuntime
            from aif.events import EventStore
            from aif.operations import OperationJournal
            from aif.protocol import ActionPlan, ActionStep, StepStatus, Task

            path, task_id, crash_at = sys.argv[1:]
            store = EventStore(path)
            journal = OperationJournal(path)
            registry = CapabilityRegistry(store=store, operations=journal)

            def effect(args):
                if crash_at == "inside_effect":
                    os._exit(73)
                return {"ok": True, "output": "durable receipt"}

            registry.register(Capability("effect", handler=effect, side_effect=True))
            save_step = store.save_step
            def save_before_crashing(task_id, step, **kwargs):
                if step.status is StepStatus.SUCCEEDED:
                    os._exit(73)
                return save_step(task_id, step, **kwargs)
            store.save_step = save_before_crashing
            task = Task(task_id=task_id, session_id="s")
            TaskRuntime(store, registry).execute_plan(task, ActionPlan(steps=[
                ActionStep(step_id="first", capability="effect"),
                ActionStep(step_id="next", capability="later"),
            ]))
        """)
        journal = OperationJournal(self.store.path)
        calls = []
        registry = CapabilityRegistry(store=self.store, operations=journal)
        registry.register(Capability("effect", side_effect=True,
                                     handler=lambda args: calls.append("duplicate")))
        registry.register(Capability("later", side_effect=True,
                                     handler=lambda args: calls.append("later")))
        runtime = TaskRuntime(self.store, registry)
        for crash_at, expected in [("after_commit", TaskStatus.SUCCEEDED),
                                   ("inside_effect", TaskStatus.PAUSED)]:
            with self.subTest(crash_at=crash_at):
                calls.clear()
                process = subprocess.run(
                    [sys.executable, "-c", child, str(self.store.path), crash_at, crash_at],
                    timeout=10, check=False)
                self.assertEqual(process.returncode, 73)
                self.assertEqual(self.store.task_status(crash_at), "running")
                result = runtime.resume(crash_at, confirmed=True, retry_uncertain=True)
                self.assertEqual(result.status, expected)
                if expected is TaskStatus.SUCCEEDED:
                    self.assertEqual(result.result["first"], "durable receipt")
                    self.assertEqual(calls, ["later"])
                else:
                    self.assertEqual(result.meta["recovery"]["step_id"], "first")
                    self.assertEqual(calls, [])
                    self.assertEqual(runtime.resume(crash_at, confirmed=True).status, expected)

    def test_ledger_records_verified_state_and_failures(self):
        from aif.surfaces.state_ledger import VerifiedStateLedger

        ledger = VerifiedStateLedger(self.temp.name + "/ledger.sqlite3")
        registry = CapabilityRegistry(PermissionPolicy(lambda: self.shell_allowed), self.store)
        registry.register(Capability("good", handler=lambda args, sid:
                                     {"ok": True, "output": {"n": 1}}))
        registry.register(Capability("bad", handler=lambda args, sid:
                                     {"ok": False, "error": "denied"}))
        runtime = TaskRuntime(self.store, registry)
        task = Task(session_id="s", goal="test")
        plan = ActionPlan(task_id=task.task_id, goal="test", steps=[
            ActionStep(step_id="a", capability="good", arguments={}),
            ActionStep(step_id="b", capability="bad", arguments={}),
        ])
        result = runtime.execute_plan(
            task, plan,
            observer=lambda: {"source": "a11y", "text": "frame: app"},
            verifier=lambda step, res, obs: res.ok,
            ledger=ledger)
        self.assertEqual(result.status, TaskStatus.FAILED)
        snap = ledger.snapshot(task.task_id)
        self.assertEqual(snap["verified"]["a"], {"n": 1})
        self.assertEqual(snap["failures"][0]["key"], "b")

    def test_registry_bridges_tool_specs(self):
        registry = CapabilityRegistry(PermissionPolicy(lambda: self.config), self.store)
        registry.sync_tool_specs(
            [{"type": "function", "function": {"name": "list_windows",
                                               "description": "d", "parameters": {}}}],
            lambda name, args, sid: {"ok": True, "output": {"name": name}},
        )
        self.assertEqual(registry.names(), ["list_windows"])
        result = registry.execute("list_windows", {})
        self.assertTrue(result.ok)
        self.assertEqual(result.output["name"], "list_windows")


if __name__ == "__main__":
    unittest.main()
