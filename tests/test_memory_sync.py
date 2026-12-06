from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from aif.memory_hub import MemoryHub
from aif.memory_sync import MemorySync


class MemorySyncTests(unittest.TestCase):
    def test_pull_imports_peer_records(self):
        with tempfile.TemporaryDirectory() as temp:
            source = MemoryHub(Path(temp) / "source.sqlite3")
            source.put("core", "memory", "name", "Alice", confidence=0.9)
            records = source.export_records()
            sync = MemorySync(Path(temp) / "local.sqlite3", peers=("peer",),
                              fetch=lambda peer: {"ok": True, "records": records})
            result = sync.sync_once()
            self.assertEqual(result["imported"], 1)
            self.assertEqual(sync.hub.get_by_key("core", "memory", "name").value,
                             "Alice")

    def test_peer_error_is_reported(self):
        with tempfile.TemporaryDirectory() as temp:
            sync = MemorySync(Path(temp) / "local.sqlite3", peers=("peer",),
                              fetch=lambda peer: (_ for _ in ()).throw(OSError("offline")))
            result = sync.sync_once()
            self.assertEqual(len(result["errors"]), 1)


if __name__ == "__main__":
    unittest.main()
