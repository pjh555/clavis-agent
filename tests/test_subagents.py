from __future__ import annotations

import threading
import time
import unittest

from aif.cognitive.subagents import SubagentManager, SubagentSpec
from aif.runtime import AIFRuntime


class SubagentTests(unittest.TestCase):
    def test_child_depth_decrements(self):
        class Result:
            task = None
            task_status = "succeeded"
            reply = ""
            usage = {}
            trace = []

        captured = {}
        runtime = object.__new__(AIFRuntime)
        runtime.handle_turn = lambda request: captured.update(request.options) or Result()
        spec = SubagentSpec("child", metadata={"max_agent_depth": 2})
        runtime._run_subagent(spec, "goal", "parent:sub:child")
        self.assertEqual(captured["max_agent_depth"], 1)

    def test_isolated_sessions_and_results(self):
        seen = []

        def runner(spec, goal, session_id):
            seen.append((spec.name, goal, session_id, spec.tools))
            return {"ok": True, "status": "succeeded",
                    "reply": spec.name + " done", "tools": ["list_windows"]}

        manager = SubagentManager(runner)
        results = manager.run_many(
            [SubagentSpec("researcher", tools=("web_search",)),
             SubagentSpec("checker", tools=("read_url",))],
            "inspect", parent_session="parent")
        self.assertTrue(all(item.ok for item in results))
        self.assertEqual([item.name for item in results],
                         ["researcher", "checker"])
        sessions = {item[2] for item in seen}
        self.assertEqual(len(sessions), 2)
        self.assertTrue(all(item.startswith("parent:sub:") for item in sessions))
        self.assertEqual(results[0].tools, ("list_windows",))

    def test_pending_approval_is_carried_from_child(self):
        proof = {"id": "approval-child-1", "binding": {"task_id": "child"}}

        def runner(spec, goal, session_id):
            return {"ok": False, "status": "waiting_confirmation",
                    "reply": "needs approval", "approval": proof,
                    "child_task_id": "child-task-1"}

        result = SubagentManager(runner).run(
            SubagentSpec("researcher"), "goal", parent_session="parent")
        self.assertFalse(result.ok)
        self.assertEqual(result.child_task_id, "child-task-1")
        self.assertEqual(result.as_dict()["approval"], proof)

    def test_runtime_collects_child_approvals(self):
        class Result:
            task_status = "waiting_confirmation"
            reply = "needs approval"
            usage = {}
            trace = []

            def __init__(self):
                class Child:
                    task_id = "child-task-1"
                    result = {}
                    meta = {"approval": {"id": "approval-child-1"},
                            "plan_approval_step": {"capability": "run_shell"}}
                self.task = Child()

        runtime = object.__new__(AIFRuntime)
        runtime.handle_turn = lambda request: Result()
        runtime.subagents = SubagentManager(
            lambda spec, goal, session, cancellation=None:
            runtime._run_subagent(spec, goal, session, cancellation))
        result = runtime.delegate_subagents(
            "goal", [{"name": "researcher"}], parent_session="parent")
        self.assertFalse(result["ok"])
        approvals = result["output"]["pending_approvals"]
        self.assertEqual(len(approvals), 1)
        self.assertEqual(approvals[0]["child_task_id"], "child-task-1")
        self.assertEqual(approvals[0]["approval"]["id"], "approval-child-1")

    def test_spec_carries_provider_route(self):
        spec = SubagentSpec.from_dict({
            "name": "fast", "provider": "fallback", "tools": ["echo"]})
        self.assertEqual(spec.provider, "fallback")
        self.assertEqual(spec.as_dict()["provider"], "fallback")

    def test_manager_turns_exceptions_into_results(self):
        def runner(spec, goal, session_id):
            raise RuntimeError("boom")

        result = SubagentManager(runner).run(
            SubagentSpec("bad"), "goal", parent_session="p")
        self.assertFalse(result.ok)
        self.assertEqual(result.status, "exception")
        self.assertIn("boom", result.error)

    def test_cancelled_parent_does_not_start_children(self):
        import threading
        calls = []
        def runner(spec, goal, session, cancellation=None):
            calls.append(spec.name)
            return {"ok": True, "reply": goal}
        cancel = threading.Event()
        cancel.set()
        manager = SubagentManager(runner)
        result = manager.run(SubagentSpec("child"), "goal",
                             cancellation=cancel)
        self.assertFalse(result.ok)
        self.assertEqual(result.status, "cancelled")
        self.assertEqual(calls, [])
        results = manager.run_many(
            [SubagentSpec("a"), SubagentSpec("b")], "goal",
            cancellation=cancel)
        self.assertEqual([item.status for item in results],
                         ["cancelled", "cancelled"])
        self.assertEqual(calls, [])

    def test_run_many_is_parallel(self):
        active = 0
        peak = 0
        lock = threading.Lock()

        def runner(spec, goal, session_id):
            nonlocal active, peak
            with lock:
                active += 1
                peak = max(peak, active)
            time.sleep(0.1)
            with lock:
                active -= 1
            return {"ok": True, "status": "succeeded", "reply": "ok"}

        results = SubagentManager(runner, max_workers=2).run_many(
            [SubagentSpec("a"), SubagentSpec("b")], "goal")
        self.assertEqual(len(results), 2)
        self.assertGreaterEqual(peak, 2)


if __name__ == "__main__":
    unittest.main()
