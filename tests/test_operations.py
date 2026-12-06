from __future__ import annotations

import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from aif.capability import Capability, CapabilityRegistry, RiskLevel
from aif.operations import OperationJournal
from aif.sqlite_store import sqlite_connection
from aif.surfaces.action_loop import Step, run as run_action_loop


class OperationJournalTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.journal = OperationJournal(Path(self.temp.name) / "aif.sqlite3")

    def tearDown(self):
        self.temp.cleanup()

    def test_done_operation_is_replayed_without_reexecution(self):
        self.journal.begin(operation_id="op", capability="demo",
                           arguments={"b": 2, "a": 1})
        token = self.journal.claim("op")
        self.assertTrue(self.journal.mark_running("op", token))
        self.assertTrue(self.journal.finish(
            operation_id="op", token=token, ok=True, output={"ok": True}))
        record = self.journal.begin(operation_id="op", capability="demo",
                                    arguments={"a": 1, "b": 2})
        self.assertEqual(record.status, "done")
        self.assertEqual(record.output, {"ok": True})

    def test_running_operation_is_not_reported_done(self):
        self.journal.begin(operation_id="op", capability="demo", arguments={})
        token = self.journal.claim("op")
        self.journal.mark_running("op", token)
        record = self.journal.begin(operation_id="op", capability="demo",
                                    arguments={})
        self.assertEqual(record.status, "running")

    def test_same_operation_id_with_different_arguments_is_rejected(self):
        self.journal.begin(operation_id="op", capability="demo",
                           arguments={"command": "one"})
        record = self.journal.begin(operation_id="op", capability="demo",
                                    arguments={"command": "two"})
        self.assertEqual(record.status, "conflict")

    def test_identity_includes_capability_and_session(self):
        self.journal.begin(operation_id="op", capability="demo", arguments={},
                           session_id="first", task_id="task")
        for capability, session, task in [("other", "first", "task"),
                                           ("demo", "other", "task"),
                                           ("demo", "first", "other")]:
            with self.subTest(capability=capability, session=session, task=task):
                record = self.journal.begin(
                    operation_id="op", capability=capability, arguments={},
                    session_id=session, task_id=task)
                self.assertEqual(record.status, "conflict")

    def test_expired_claim_cannot_start_or_finish_reclaimed_operation(self):
        self.journal.begin(operation_id="op", capability="demo", arguments={})
        with patch("aif.operations.time.time", return_value=100):
            first = self.journal.claim("op")
        with patch("aif.operations.time.time", return_value=140):
            second = self.journal.claim("op")
            self.assertFalse(self.journal.mark_running("op", first))
            self.assertTrue(self.journal.mark_running("op", second))
            self.assertFalse(self.journal.finish(operation_id="op", token=first, ok=True))
            self.assertTrue(self.journal.finish(operation_id="op", token=second, ok=True))

    def test_persisted_arguments_and_output_are_redacted(self):
        self.journal.begin(
            operation_id="op", capability="demo",
            arguments={"api_key": "sk-abcdefghijklmnop1234",
                       "command": "export TOKEN=secret-value"})
        with sqlite3.connect(self.journal.path) as db:
            stored = db.execute(
                "SELECT arguments FROM capability_operations WHERE operation_id='op'"
            ).fetchone()[0]
        self.assertNotIn("sk-abcdefghijklmnop1234", stored)
        self.assertNotIn("secret-value", stored)
        self.assertIn("[REDACTED]", stored)
        token = self.journal.claim("op")
        self.assertTrue(self.journal.mark_running("op", token))
        self.assertTrue(self.journal.finish(
            operation_id="op", token=token, ok=True,
            output={"access_token": "secret-token-value", "ok": True}))
        with sqlite3.connect(self.journal.path) as db:
            output = db.execute(
                "SELECT output FROM capability_operations WHERE operation_id='op'"
            ).fetchone()[0]
        self.assertNotIn("secret-token-value", output)
        self.assertIn("[REDACTED]", output)


class CapabilityOperationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.calls = []
        journal = OperationJournal(Path(self.temp.name) / "aif.sqlite3")
        self.registry = CapabilityRegistry(operations=journal)
        self.journal = journal

        def handler(arguments, session_id=""):
            self.calls.append(dict(arguments))
            return {"ok": True, "output": {"n": len(self.calls)}}

        self.registry.register(Capability(
            "demo", handler=handler, side_effect=True, idempotent=False,
            risk=RiskLevel.LOW))

    def tearDown(self):
        self.temp.cleanup()

    def test_successful_operation_is_replayed(self):
        first = self.registry.execute("demo", {"value": 1}, operation_id="op")
        second = self.registry.execute("demo", {"value": 1}, operation_id="op")
        self.assertTrue(first.ok)
        self.assertTrue(second.ok)
        self.assertTrue(second.cached)
        self.assertEqual(second.output, first.output)
        self.assertEqual(len(self.calls), 1)

    def test_confirmation_argument_is_not_authority_and_preflight_can_pause(self):
        calls = []

        def android_tool(args):
            calls.append(args["confirm"])
            if not args["confirm"]:
                return {"ok": True, "requires_confirmation": True}
            return {"ok": True, "output": "completed"}

        self.registry.register(Capability("android_semantic", handler=android_tool, side_effect=True))
        forged = self.registry.execute("android_semantic", {"confirm": True}, operation_id="forged")
        self.assertTrue(forged.requires_confirmation)
        self.assertEqual(calls, [])
        args = {"goal": "test"}
        paused = self.registry.execute("android_semantic", args, operation_id="op")
        self.assertTrue(paused.requires_confirmation)
        self.assertFalse(paused.ok)
        self.assertEqual(self.journal.get("op").status, "pending")
        rejected = self.registry.execute(
            "android_semantic", args, operation_id="op", confirmed=True, authorize=lambda: False)
        self.assertFalse(rejected.ok)
        self.assertEqual(calls, [False])
        allowed = self.registry.execute(
            "android_semantic", args, operation_id="op", confirmed=True, authorize=lambda: True)
        self.assertTrue(allowed.ok)
        self.assertEqual(calls, [False, True])

    def test_interrupted_running_operation_requires_confirmation(self):
        self.journal.begin(operation_id="op", capability="demo",
                           arguments={"value": 1})
        token = self.journal.claim("op")
        self.journal.mark_running("op", token)
        blocked = self.registry.execute("demo", {"value": 1}, operation_id="op")
        self.assertFalse(blocked.ok)
        self.assertTrue(blocked.requires_confirmation)
        self.assertEqual(blocked.meta["previous_status"], "running")
        self.assertEqual(len(self.calls), 0)

        retried = self.registry.execute("demo", {"value": 1}, operation_id="op",
                                        retry_uncertain=True)
        self.assertFalse(retried.ok)
        self.assertEqual(len(self.calls), 0)

    def test_timed_out_worker_remains_exclusive_and_persists_its_late_result(self):
        started = threading.Event()
        release = threading.Event()

        def slow(_arguments):
            started.set()
            release.wait(2)
            return {"output": "finished"}

        self.registry.register(Capability(
            "slow", handler=slow, side_effect=True, timeout_seconds=0.1))
        try:
            result = self.registry.execute("slow", operation_id="op")
            self.assertTrue(result.timed_out)
            self.assertTrue(started.is_set())
            retry = self.registry.execute("slow", operation_id="op", retry_uncertain=True)
            self.assertFalse(retry.ok)
        finally:
            release.set()
            self.registry.shutdown_workers(timeout=2)
        replay = self.registry.execute("slow", operation_id="op")
        self.assertTrue(replay.cached)
        self.assertEqual(replay.output, "finished")

    def test_unknown_operation_id_with_different_arguments_is_rejected(self):
        self.registry.execute("demo", {"value": 1}, operation_id="op")
        conflict = self.registry.execute("demo", {"value": 2}, operation_id="op")
        self.assertFalse(conflict.ok)
        self.assertTrue(conflict.meta["conflict"])
        self.assertEqual(len(self.calls), 1)


class ActionLoopOperationTests(unittest.TestCase):
    def test_step_operation_id_is_forwarded_when_supported(self):
        seen = []

        def execute(tool, arguments, operation_id=""):
            seen.append((tool, arguments, operation_id))
            return {"ok": True, "output": {}}

        result = run_action_loop(
            [Step("demo", {"value": 1}, operation_id="op")], execute=execute)
        self.assertTrue(result["ok"])
        self.assertEqual(seen, [("demo", {"value": 1}, "op")])

    def test_two_argument_executor_still_works(self):
        seen = []

        def execute(tool, arguments):
            seen.append((tool, arguments))
            return {"ok": True, "output": {}}

        result = run_action_loop(
            [Step("demo", {"value": 1}, operation_id="op")], execute=execute)
        self.assertTrue(result["ok"])
        self.assertEqual(seen, [("demo", {"value": 1})])


    def test_reconcile_abandons_pending_for_cancelled_task(self):
        with tempfile.TemporaryDirectory() as temp:
            journal = OperationJournal(Path(temp) / "aif.sqlite3")
            journal.begin(operation_id="op2", capability="app_task",
                          arguments={}, task_id="cancelled-task")
            with sqlite_connection(journal.path) as db:
                db.execute("CREATE TABLE IF NOT EXISTS tasks (task_id TEXT PRIMARY KEY, status TEXT)")
                db.execute("INSERT INTO tasks(task_id,status) VALUES(?,?)",
                           ("cancelled-task", "cancelled"))
            result = journal.reconcile_stale()
            self.assertEqual(result["pending_abandoned"], 1)
            self.assertEqual(journal.get("op2").status, "failed")

    def test_reconcile_stale_running_is_uncertain_not_replayed(self):
        with tempfile.TemporaryDirectory() as temp:
            journal = OperationJournal(Path(temp) / "aif.sqlite3")
            journal.begin(operation_id="op", capability="app_task",
                          arguments={"x": 1})
            token = journal.claim("op")
            self.assertTrue(token)
            self.assertTrue(journal.mark_running("op", token))
            # Rewind the started timestamp so the lease is stale.
            with sqlite_connection(journal.path) as db:
                db.execute("UPDATE capability_operations SET started_ts=? "
                           "WHERE operation_id='op'", (1,))
            result = journal.reconcile_stale(running_timeout=1)
            self.assertEqual(result["running_uncertain"], 1)
            self.assertEqual(journal.get("op").status, "uncertain")
            self.assertIsNone(journal.claim("op"))

if __name__ == "__main__":
    unittest.main()


class OperationRetentionTests(unittest.TestCase):
    def test_prune_removes_old_terminal_rows_only(self):
        import sqlite3

        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "aif.sqlite3"
            journal = OperationJournal(path)
            for op in ("old", "active"):
                journal.begin(operation_id=op, capability="demo", arguments={})
                token = journal.claim(op)
                journal.mark_running(op, token)
                journal.finish(operation_id=op, token=token, ok=True, output={})
            with sqlite3.connect(path) as db:
                db.execute("UPDATE capability_operations SET finished_ts=1 "
                           "WHERE operation_id='old'")
            self.assertEqual(journal.prune(keep_days=1), 1)
            self.assertIsNotNone(journal.get("active"))
            self.assertIsNone(journal.get("old"))
