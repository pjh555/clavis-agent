from __future__ import annotations

import unittest

from aif.agents.dag import Subtask, SubtaskGraph


class AgentDagTests(unittest.TestCase):
    def test_dependency_order_and_evidence(self):
        order = []
        graph = SubtaskGraph([
            Subtask("extract", "word", "extract table"),
            Subtask("chart", "excel", "create chart", depends_on=("extract",)),
        ])
        result = graph.run(lambda task: order.append(task.id) or {
            "ok": True, "output": {"app": task.app},
            "evidence": {"app": task.app}})
        self.assertTrue(result.ok)
        self.assertEqual(order, ["extract", "chart"])
        self.assertEqual(result.tasks[1]["evidence"]["app"], "excel")

    def test_failed_dependency_skips_downstream(self):
        executed = []
        graph = SubtaskGraph([
            Subtask("a", "one", "a"),
            Subtask("b", "two", "b", depends_on=("a",)),
        ])
        result = graph.run(lambda task: executed.append(task.id) or {
            "ok": False, "error": "boom"})
        self.assertFalse(result.ok)
        self.assertEqual(executed, ["a"])
        self.assertEqual(result.tasks[1]["status"], "skipped")

    def test_duplicate_ids_are_rejected(self):
        result = SubtaskGraph([Subtask("a", "x", "1"), Subtask("a", "y", "2")]).run(
            lambda task: {"ok": True})
        self.assertFalse(result.ok)

    def test_independent_apps_run_in_parallel_but_same_app_serializes(self):
        import threading
        import time

        active = 0
        peak = 0
        lock = threading.Lock()

        def execute(task):
            nonlocal active, peak
            with lock:
                active += 1
                peak = max(peak, active)
            time.sleep(0.08)
            with lock:
                active -= 1
            return {"ok": True}

        parallel = SubtaskGraph([
            Subtask("a", "one", "a"),
            Subtask("b", "two", "b"),
        ], max_workers=2).run(execute)
        self.assertTrue(parallel.ok)
        self.assertGreaterEqual(peak, 2)

        active = peak = 0
        serial = SubtaskGraph([
            Subtask("a", "same", "a"),
            Subtask("b", "same", "b"),
        ], max_workers=2).run(execute)
        self.assertTrue(serial.ok)
        self.assertEqual(peak, 1)


if __name__ == "__main__":
    unittest.main()
