from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from aif.memory_facade import UnifiedMemory


class MemoryFacadeTests(unittest.TestCase):
    def test_recall_combines_facts_and_user_model(self):
        with tempfile.TemporaryDirectory() as temp:
            memory = UnifiedMemory(Path(temp) / "aif.sqlite3")
            memory.remember_fact("preferred_browser", "Firefox")
            memory.user.set("risk_tolerance", "strict")
            hits = memory.recall("browser", session_id="s", goal="browser")
            self.assertTrue(any(hit.source == "fact" for hit in hits))
            self.assertTrue(any(hit.source == "user" for hit in hits))

    def test_write_conflict_and_ttl_expiry(self):
        with tempfile.TemporaryDirectory() as temp:
            memory = UnifiedMemory(Path(temp) / "aif.sqlite3")
            first = memory.remember("knowledge", "fact", "name", "Alice",
                                    confidence=0.9)
            self.assertEqual(first["status"], "inserted")
            conflict = memory.remember("knowledge", "fact", "name", "Bob",
                                       confidence=0.2)
            self.assertEqual(conflict["status"], "conflict")
            self.assertEqual(memory.hub.get_by_key("knowledge", "fact", "name").value,
                             "Alice")
            memory.remember("knowledge", "fact", "temp", "value",
                            confidence=0.8, ttl_days=-0.001)
            self.assertGreaterEqual(memory.expire(), 1)
            self.assertIsNone(memory.hub.get_by_key("knowledge", "fact", "temp"))

    def test_context_block_is_bounded(self):
        with tempfile.TemporaryDirectory() as temp:
            memory = UnifiedMemory(Path(temp) / "aif.sqlite3")
            memory.remember_fact("name", "Alice")
            block = memory.context_block("name", session_id="s")
            self.assertIn("Unified memory", block)
            self.assertIn("Alice", block)


if __name__ == "__main__":
    unittest.main()
