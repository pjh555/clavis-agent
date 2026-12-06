from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from aif.preferences import PreferenceStore


class PreferenceTests(unittest.TestCase):
    def test_repeated_choice_wins(self):
        with tempfile.TemporaryDirectory() as temp:
            store = PreferenceStore(Path(temp) / "aif.sqlite3")
            store.observe("control", "close", "X", weight=3)
            store.observe("control", "close", "取消", weight=1)
            self.assertEqual(store.preferred("control", "close", ["X", "取消"]), "X")
            self.assertEqual(store.snapshot("control")["preferences"][0]["value"], "X")


if __name__ == "__main__":
    unittest.main()
