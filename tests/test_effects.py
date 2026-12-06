from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from aif.planning.effects import (
    ProbeReconciler, clipboard_probe, file_probe, text_readback_probe,
)
from aif.planning.models import PlanNode


class EffectProbeTests(unittest.TestCase):
    def test_clipboard_probe_verifies_write(self):
        probe = clipboard_probe(lambda: {"ok": True, "output": "hello"})
        node = PlanNode("a", "write", capability="set_clipboard",
                        arguments={"text": "hello"})
        value = probe(node, "timeout", None, None)
        self.assertEqual(value["status"], "done")

    def test_clipboard_probe_reports_not_done_for_empty(self):
        probe = clipboard_probe(lambda: "（剪贴板为空）")
        node = PlanNode("a", "write", capability="set_clipboard",
                        arguments={"text": "hello"})
        self.assertEqual(probe(node, "timeout", None, None), "not_done")

    def test_text_and_file_probes(self):
        text = text_readback_probe(lambda: "hello world")
        node = PlanNode("a", "type", capability="type_text",
                        arguments={"text": "hello"})
        self.assertEqual(text(node, "timeout", None, None)["status"], "done")
        import tempfile
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "out.txt"
            path.write_text("ok")
            probe = file_probe(lambda item: str(path))
            self.assertEqual(probe(node, "timeout", None, None), "done")

    def test_probe_reconciler_falls_back(self):
        calls = []
        fallback = lambda node, error, run, context: (
            calls.append(error) or "unknown")
        reconciler = ProbeReconciler({}, fallback)
        self.assertEqual(reconciler(
            PlanNode("a", "a", capability="set_clipboard"),
            "err", None, None), "unknown")
        self.assertEqual(calls, ["err"])


if __name__ == "__main__":
    unittest.main()
