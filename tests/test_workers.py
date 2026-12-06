from __future__ import annotations

import contextvars
import threading
import tempfile
import time
import unittest
from pathlib import Path

from aif.capability import Capability, CapabilityRegistry
from aif.operations import OperationJournal
from aif.resources import ResourceArbiter
from aif.terminal.execution_composition import run_device_surface
from aif.workers import WorkerPool


class WorkerPoolTests(unittest.TestCase):
    def test_returns_value(self):
        pool = WorkerPool(limit=2)
        outcome = pool.run(lambda: 42, timeout=1)
        self.assertTrue(outcome.ok)
        self.assertEqual(outcome.value, 42)

    def test_context_variables_propagate_to_worker(self):
        pool = WorkerPool(limit=2)
        token_var = contextvars.ContextVar("token", default="missing")
        token_var.set("visible")
        outcome = pool.run(lambda: token_var.get(), timeout=1)
        self.assertTrue(outcome.ok)
        self.assertEqual(outcome.value, "visible")

    def test_timeout_keeps_worker_tracked_until_it_finishes(self):
        pool = WorkerPool(limit=2)
        started = threading.Event()

        def slow():
            started.set()
            time.sleep(0.25)
            return "late"

        outcome = pool.run(slow, timeout=0.02)
        self.assertTrue(outcome.timed_out)
        self.assertGreaterEqual(pool.stats()["active"], 1)
        self.assertTrue(started.wait(1))
        deadline = time.time() + 1
        while pool.stats()["active"] and time.time() < deadline:
            time.sleep(0.01)
        self.assertEqual(pool.stats()["active"], 0)

    def test_concurrency_limit_reports_overload(self):
        pool = WorkerPool(limit=1)
        outcome = pool.run(lambda: time.sleep(0.2), timeout=0.01)
        self.assertTrue(outcome.timed_out)
        second = pool.run(lambda: "never", timeout=0.1)
        self.assertTrue(second.overloaded)

    def test_exception_is_returned(self):
        pool = WorkerPool(limit=1)
        outcome = pool.run(lambda: 1 / 0, timeout=1)
        self.assertFalse(outcome.ok)
        self.assertIsInstance(outcome.error, ZeroDivisionError)

    def test_shutdown_joins_active_workers(self):
        pool = WorkerPool(limit=2)
        pool.run(lambda: time.sleep(0.3), timeout=0.01)
        result = pool.shutdown(timeout=1)
        self.assertEqual(result["active"], 0)
        self.assertGreaterEqual(result["joined"], 0)
        self.assertTrue(pool.run(lambda: None, timeout=1).overloaded)

    def test_device_lease_survives_timeout_and_allows_unrelated_work(self):
        entered, release = threading.Event(), threading.Event()
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            journal = OperationJournal(root / "state.sqlite3")
            first = CapabilityRegistry(operations=journal,
                                       resources=ResourceArbiter(root / "locks"))
            second = CapabilityRegistry(operations=journal,
                                        resources=ResourceArbiter(root / "locks"))
            calls = []

            def slow(_args):
                entered.set()
                release.wait(3)
                return {"ok": True}

            first.register(Capability("app_task", side_effect=True,
                                      timeout_seconds=0.05, handler=slow))
            second.register(Capability("focus_window", side_effect=True,
                                       handler=lambda _: calls.append("focus") or {"ok": True}))
            second.register(Capability("set_audio_volume", side_effect=True,
                                       handler=lambda _: calls.append("audio") or {"ok": True}))
            try:
                outcome = first.execute("app_task", operation_id="slow")
                self.assertTrue(outcome.timed_out)
                self.assertTrue(entered.is_set())
                blocked = second.execute("focus_window", operation_id="focus")
                self.assertEqual(blocked.meta["resource_busy"], ["desktop"])
                status, _ = run_device_surface(
                    second.resources, "office_insert_text",
                    lambda: calls.append("office") or {"ok": True})
                self.assertEqual(status, 409)
                self.assertTrue(second.execute("set_audio_volume", operation_id="audio").ok)
                self.assertEqual(calls, ["audio"])
            finally:
                release.set()
                self.assertEqual(first.shutdown_workers(timeout=2)["active"], 0)
            self.assertTrue(second.execute("focus_window", operation_id="focus").ok)
            self.assertEqual(calls, ["audio", "focus"])


if __name__ == "__main__":
    unittest.main()
