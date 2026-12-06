from __future__ import annotations

import subprocess
import sys
import unittest
from pathlib import Path


class EvalGateTests(unittest.TestCase):
    def test_fake_scenarios_and_baseline_pass(self):
        root = Path(__file__).resolve().parents[1]
        completed = subprocess.run(
            [sys.executable, str(root / "evals" / "run.py"), "--json"],
            cwd=root, capture_output=True, text=True, timeout=30)
        self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
        self.assertIn('"ok": true', completed.stdout)


if __name__ == "__main__":
    unittest.main()
