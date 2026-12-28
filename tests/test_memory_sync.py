from __future__ import annotations

import tempfile
import threading
import unittest
from pathlib import Path

from aif.memory_hub import MemoryHub
from aif.memory_sync import MemorySync


class MemorySyncTests(unittest.TestCase):
    def test_blocked_peer_does_not_write_or_start_another_fetch_after_stop(self):
        with tempfile.TemporaryDirectory() as temp:
            hub = MemoryHub(Path(temp) / "worker.sqlite3")
            entered, release = threading.Event(), threading.Event()
            calls = []

            def fetch(peer):
                calls.append(peer)
                entered.set()
                release.wait(3)
                return {"records": [{}]}

            sync = MemorySync(hub, peers=("first", "second"), fetch=fetch)
            self.assertIs(sync.hub, hub)
            sync.start()
            try:
                self.assertTrue(entered.wait(2))
                self.assertFalse(sync.stop(timeout=0))
            finally:
                release.set()
                self.assertTrue(sync.stop(timeout=2))
            self.assertEqual(calls, ["first"])
            self.assertEqual(sync.last["imported"], 0)
            self.assertFalse(sync.last["errors"])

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
