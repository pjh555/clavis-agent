from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from aif.surfaces.state_ledger import VerifiedStateLedger


class VerifiedStateLedgerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.ledger = VerifiedStateLedger(Path(self.temp.name) / "ledger.sqlite3")

    def tearDown(self):
        self.temp.cleanup()

    def test_checkpoint_and_snapshot(self):
        self.ledger.checkpoint("t1", "search", [{"url": "https://example.com"}],
                               evidence={"source": "a11y"})
        snap = self.ledger.snapshot("t1")
        self.assertEqual(snap["verified"]["search"][0]["url"], "https://example.com")
        self.assertEqual(snap["failures"], [])

    def test_failure_evidence_is_kept_separately(self):
        self.ledger.checkpoint("t2", "search", {"ok": 1})
        self.ledger.fail("t2", "open", {"error": "launch disabled"})
        snap = self.ledger.snapshot("t2")
        self.assertEqual(snap["verified"]["search"], {"ok": 1})
        self.assertEqual(snap["failures"][0]["key"], "open")
        self.assertEqual(snap["failures"][0]["evidence"]["error"], "launch disabled")

    def test_latest_checkpoint_wins(self):
        self.ledger.checkpoint("t3", "search", {"n": 1})
        self.ledger.checkpoint("t3", "search", {"n": 2})
        snap = self.ledger.snapshot("t3")
        self.assertEqual(snap["verified"]["search"], {"n": 2})

    def test_clear(self):
        self.ledger.checkpoint("t4", "a", 1)
        self.ledger.clear("t4")
        self.assertEqual(self.ledger.snapshot("t4")["verified"], {})


if __name__ == "__main__":
    unittest.main()
