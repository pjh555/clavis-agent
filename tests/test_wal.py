from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from aif.interaction import WriteAheadLog


class WriteAheadLogTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.wal = WriteAheadLog(Path(self.temp.name) / "wal.sqlite3")

    def tearDown(self):
        self.temp.cleanup()

    def test_commit_rolls_forward(self):
        self.wal.begin("t1")
        self.wal.write("t1", "turn", {"id": 1})
        self.wal.commit("t1")
        applied = []
        result = self.wal.recover(lambda state: applied.append(state))
        self.assertEqual(applied, [{"turn": {"id": 1}}])
        self.assertEqual(result["rolled_forward"], 1)

    def test_uncommitted_rolls_back(self):
        self.wal.begin("t2")
        self.wal.write("t2", "turn", {"id": 2})
        applied = []
        result = self.wal.recover(lambda state: applied.append(state))
        self.assertEqual(applied, [])
        self.assertEqual(result["rolled_back"], 1)
        self.assertEqual(self.wal.entries("t2"), {})

    def test_entries_preserve_write_order(self):
        self.wal.begin("t3")
        self.wal.write("t3", "a", 1)
        self.wal.write("t3", "b", 2)
        self.assertEqual(self.wal.entries("t3"), {"a": 1, "b": 2})

    def test_uncommitted_loop_state_restores_before_image(self):
        self.wal.begin("state")
        self.wal.write("state", "loop_state_before", {"interval": 30})
        applied = []
        self.wal.recover(lambda state: applied.append(state))
        self.assertEqual(applied, [{"loop_state": {"interval": 30}}])

    def test_abort_discards_entries(self):
        self.wal.begin("t4")
        self.wal.write("t4", "x", 1)
        self.wal.abort("t4")
        self.assertEqual(self.wal.entries("t4"), {})
        self.assertEqual(self.wal.recover(lambda s: None)["rolled_back"], 0)


if __name__ == "__main__":
    unittest.main()
