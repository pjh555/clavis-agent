from __future__ import annotations

import unittest

from aif.execution import ExecutionCore, ExecutionError, ExecutionRequest


class ExecutionCoreTests(unittest.TestCase):
    def test_commands_events_and_tasks_share_one_dispatcher(self):
        core = ExecutionCore()
        core.register("command", "echo", lambda value: dict(value))
        core.register("event", "wake", lambda value: {"seen": value["text"]})
        core.register("task", "cancel", lambda value: {"cancelled": True})
        self.assertEqual(core.run("command", "echo", {"value": 1}), {"value": 1})
        self.assertEqual(core.run("event", "wake", {"text": "hi"}), {"seen": "hi"})
        outcome = core.execute(ExecutionRequest("task", "cancel", {}))
        self.assertEqual(outcome.status, "done")
        self.assertTrue(outcome.value["cancelled"])

    def test_handler_failure_is_a_failed_terminal_outcome(self):
        core = ExecutionCore()

        def broken(_payload):
            raise OSError("disk")

        core.register("command", "broken", broken)
        outcome = core.execute(ExecutionRequest("command", "broken", {}))
        self.assertEqual(outcome.status, "failed")
        with self.assertRaisesRegex(ExecutionError, "disk"):
            outcome.unwrap()


if __name__ == "__main__":
    unittest.main()
