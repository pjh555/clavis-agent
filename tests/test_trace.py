from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from aif.operations import OperationJournal
from aif.terminal.structured_log import EventLogger
from aif.trace import current_trace, trace_scope


class TraceTests(unittest.TestCase):
    def test_scope_generates_and_nests(self):
        self.assertEqual(current_trace(), "")
        with trace_scope() as outer:
            self.assertTrue(outer.startswith("trace_"))
            with trace_scope() as inner:
                self.assertEqual(inner, outer)
        self.assertEqual(current_trace(), "")

    def test_structured_log_records_current_trace(self):
        with trace_scope("trace_demo"):
            record = EventLogger().emit("info", "http", "ok")
        self.assertEqual(record.trace_id, "trace_demo")
        self.assertEqual(record.as_dict()["trace_id"], "trace_demo")

    def test_operation_journal_records_trace(self):
        with tempfile.TemporaryDirectory() as temp:
            journal = OperationJournal(Path(temp) / "aif.sqlite3")
            with trace_scope("trace_op"):
                journal.begin(operation_id="op", capability="demo", arguments={},
                              trace_id=current_trace())
            self.assertEqual(journal.get("op").meta["trace_id"], "trace_op")


if __name__ == "__main__":
    unittest.main()
