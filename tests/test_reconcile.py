from __future__ import annotations

import threading
import unittest

from aif.operations import CLAIMED, DONE, FAILED, RUNNING, Operation
from aif.planning.models import PlanNode
from aif.planning.reconcile import JournalReconciler, VerifierReconciler
from aif.planning.runtime import NodeContext, PlanRun


def context(node):
    plan = type("P", (), {"plan_id": "p"})()
    run = PlanRun(plan=plan)
    return NodeContext(node=node, run=run, cancel=threading.Event(),
                       deadline=9999999999.0)


class _Journal:
    def __init__(self, status, output=None):
        self.status = status
        self.output = output

    def get(self, operation_id):
        return Operation(operation_id, self.status, output=self.output)


class ReconcileTests(unittest.TestCase):
    def test_done_operation_short_circuits_failure(self):
        node = PlanNode("a", "a", capability="set_clipboard",
                        metadata={"operation_id": "op1"})
        reconciler = JournalReconciler(_Journal(DONE, {"text": "ok"}))
        value = reconciler(node, "timeout", PlanRun(plan=node), context(node))
        self.assertEqual(value["status"], "done")
        self.assertEqual(value["output"], {"text": "ok"})

    def test_failed_or_pending_operation_allows_replan(self):
        for status in (FAILED, CLAIMED):
            node = PlanNode("a", "a", capability="set_clipboard",
                            metadata={"operation_id": "op1"})
            reconciler = JournalReconciler(_Journal(status))
            self.assertEqual(
                reconciler(node, "error", PlanRun(plan=node), context(node)),
                "not_done")

    def test_running_operation_is_unknown(self):
        node = PlanNode("a", "a", capability="set_clipboard",
                        metadata={"operation_id": "op1"})
        reconciler = JournalReconciler(_Journal(RUNNING))
        value = reconciler(node, "error", PlanRun(plan=node), context(node))
        self.assertEqual(value["status"], "unknown")

    def test_no_device_verifier_failure_is_not_done(self):
        def verifier(node, result, context):
            raise RuntimeError("android snapshot failed")
        node = PlanNode("a", "a", capability="android_current_activity",
                        verify=(type("V", (), {"kind": "text"})(),))
        value = VerifierReconciler(verifier)(
            node, "没有可用的 ADB Android 设备", PlanRun(plan=node),
            context(node))
        self.assertEqual(value, "not_done")

    def test_no_operation_falls_back_to_unknown_for_side_effect(self):
        node = PlanNode("a", "a", capability="set_clipboard")
        reconciler = JournalReconciler(None)
        self.assertEqual(
            reconciler(node, "error", PlanRun(plan=node), context(node)),
            "unknown")


if __name__ == "__main__":
    unittest.main()
