from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from aif.interaction.checkpoint import TurnCheckpointer


class TurnCheckpointerTests(unittest.TestCase):
    def test_terminal_states_are_explicit_and_immutable(self):
        with tempfile.TemporaryDirectory() as temp:
            checkpoint = TurnCheckpointer(Path(temp) / "turns.sqlite3")
            checkpoint.save(1, "request", {"value": 1})
            checkpoint.fail(1, {"error": "boom"})
            self.assertEqual(checkpoint.phase(1), "failed")
            self.assertFalse(checkpoint.save(1, "graph:orient", {"late": True}))
            checkpoint.complete(1, {"late": True})
            self.assertEqual(checkpoint.phase(1), "failed")
            self.assertEqual(checkpoint.pending(), [])

    def test_cancelled_turn_is_not_pending(self):
        with tempfile.TemporaryDirectory() as temp:
            checkpoint = TurnCheckpointer(Path(temp) / "turns.sqlite3")
            checkpoint.save(2, "observe", {})
            checkpoint.cancel(2, {"reason": "shutdown"})
            self.assertEqual(checkpoint.phase(2), "cancelled")
            self.assertEqual(checkpoint.pending(), [])

    def test_id_watermark_includes_failed_turns(self):
        with tempfile.TemporaryDirectory() as temp:
            checkpoint = TurnCheckpointer(Path(temp) / "turns.sqlite3")
            checkpoint.fail(12, {"error": "before turn store"})
            self.assertEqual(checkpoint.next_id(), 13)


if __name__ == "__main__":
    unittest.main()
