from __future__ import annotations

import sqlite3
import tempfile
import time
import unittest
from pathlib import Path

from aif.memory_hub import MemoryHub


class MemoryHybridTests(unittest.TestCase):
    def test_hybrid_ranking_prefers_relevant_confident_record(self):
        with tempfile.TemporaryDirectory() as temp:
            hub = MemoryHub(Path(temp) / "memory.sqlite3")
            hub.put("context", "preference", "theme", "深色主题",
                    source="user", confidence=0.95,
                    meta={"importance": 0.9})
            hub.put("context", "preference", "other", "浅色主题",
                    source="system", confidence=0.2,
                    meta={"importance": 0.1})
            hits = hub.search("深色主题", namespaces=("context",), limit=5)
            self.assertTrue(hits)
            self.assertEqual(hits[0].value, "深色主题")
            self.assertGreater(hits[0].score, 0.0)

    def test_consolidation_removes_low_confidence_old_records(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "memory.sqlite3"
            hub = MemoryHub(path)
            keep_id = hub.put("context", "preference", "keep", "保留",
                              confidence=0.9)
            drop_id = hub.put("context", "preference", "drop", "删除",
                              confidence=0.01)
            with sqlite3.connect(path) as db:
                db.execute(
                    "UPDATE memory_records SET updated_at=? WHERE id=?",
                    (time.time() - 365 * 86400, drop_id))
                db.commit()
            report = hub.consolidate(min_age_days=30, min_confidence=0.1)
            self.assertGreaterEqual(report["removed"], 1)
            self.assertIsNotNone(hub.get(keep_id))
            self.assertIsNone(hub.get(drop_id))


if __name__ == "__main__":
    unittest.main()
