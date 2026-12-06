from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from aif.memory_hub import MemoryHub


class MemoryPortabilityTests(unittest.TestCase):
    def test_export_import_and_conflict_resolution(self):
        with tempfile.TemporaryDirectory() as temp:
            source = MemoryHub(Path(temp) / "source.sqlite3")
            source.put("core", "memory", "name", "Alice", confidence=0.9)
            records = source.export_records(namespaces=("core",))
            target = MemoryHub(Path(temp) / "target.sqlite3")
            result = target.import_records(records)
            self.assertEqual(result["imported"], 1)
            self.assertEqual(target.get_by_key("core", "memory", "name").value,
                             "Alice")

            low = MemoryHub(Path(temp) / "low.sqlite3")
            low.put("core", "memory", "name", "Bob", confidence=0.4)
            result = target.import_records(
                low.export_records(namespaces=("core",)))
            self.assertEqual(result["conflicts"], 1)
            self.assertEqual(target.get_by_key("core", "memory", "name").value,
                             "Alice")


if __name__ == "__main__":
    unittest.main()
