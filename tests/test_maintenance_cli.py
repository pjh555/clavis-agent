from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path


class MaintenanceCliTests(unittest.TestCase):
    def test_dry_run_then_apply(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            old = root / "old.txt"
            old.write_text("old", encoding="utf-8")
            stamp = time.time() - 10 * 86400
            os.utime(old, (stamp, stamp))
            script = Path(__file__).resolve().parents[1] / "maintenance.py"
            dry = subprocess.run([sys.executable, str(script), "--root", str(root),
                                  "--keep-days", "1", "--json"],
                                 capture_output=True, text=True, check=True)
            report = json.loads(dry.stdout)
            self.assertEqual(len(report["candidates"]), 1)
            self.assertTrue(old.exists())
            applied = subprocess.run([sys.executable, str(script), "--root", str(root),
                                      "--keep-days", "1", "--apply", "--json"],
                                     capture_output=True, text=True, check=True)
            self.assertEqual(json.loads(applied.stdout)["result"]["removed"], 1)
            self.assertFalse(old.exists())


if __name__ == "__main__":
    unittest.main()
