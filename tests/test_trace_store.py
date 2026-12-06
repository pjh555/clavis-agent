from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from aif.observability import TraceStore


class TraceStoreTests(unittest.TestCase):
    def test_span_tree(self):
        with tempfile.TemporaryDirectory() as temp:
            store = TraceStore(Path(temp) / "aif.sqlite3")
            with store.span("trace_1", "turn", "chat") as parent:
                with store.span("trace_1", "tool", "read_url", parent_id=parent,
                                attrs={"tool": "read_url"}):
                    pass
            rows = store.tree("trace_1")
            self.assertEqual([row["kind"] for row in rows], ["turn", "tool"])

    def test_error_span_is_recorded(self):
        with tempfile.TemporaryDirectory() as temp:
            store = TraceStore(Path(temp) / "aif.sqlite3")
            with self.assertRaises(RuntimeError):
                with store.span("trace_2", "tool", "bad"):
                    raise RuntimeError("boom")
            rows = store.tree("trace_2")
            self.assertEqual(rows[0]["status"], "error")
            self.assertIn("boom", rows[0]["attrs"]["error"])

    def test_span_attrs_are_redacted(self):
        with tempfile.TemporaryDirectory() as temp:
            store = TraceStore(Path(temp) / "aif.sqlite3")
            with store.span("trace_3", "tool", "run_shell",
                            attrs={"api_key": "sk-abcdefghijklmnop1234",
                                   "command": "export TOKEN=secret-value"}):
                pass
            attrs = store.tree("trace_3")[0]["attrs"]
            self.assertNotIn("sk-abcdefghijklmnop1234", str(attrs))
            self.assertNotIn("secret-value", str(attrs))
            self.assertIn("[REDACTED]", str(attrs))


if __name__ == "__main__":
    unittest.main()
