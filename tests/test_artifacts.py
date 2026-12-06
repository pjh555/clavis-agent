from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from aif.artifacts import ArtifactStore


class ArtifactStoreTests(unittest.TestCase):
    def test_put_get_page_and_list(self):
        with tempfile.TemporaryDirectory() as temp:
            store = ArtifactStore(Path(temp) / "aif.sqlite3")
            ref = store.put({"text": "0123456789" * 100},
                            session_id="s", task_id="t",
                            capability="read_url")
            self.assertTrue(ref.id.startswith("art_"))
            first = store.get(ref.id, offset=0, limit=20)
            self.assertEqual(len(first["text"]), 20)
            self.assertGreater(first["next_offset"], 0)
            second = store.get(ref.id, offset=first["next_offset"], limit=20)
            self.assertEqual(second["text"], ("0123456789" * 100)[20:40])
            self.assertEqual(store.get("missing"), None)
            rows = store.list(session_id="s")
            self.assertEqual(rows[0]["artifact_id"], ref.id)
            self.assertEqual(store.stats()["count"], 1)
            self.assertEqual(store.stats()["referenced"], 0)

    def test_references_prevent_gc_until_released(self):
        with tempfile.TemporaryDirectory() as temp:
            store = ArtifactStore(Path(temp) / "aif.sqlite3")
            ref = store.put("payload", session_id="s", task_id="t")
            store.retain(ref.id, "task", "t")
            self.assertEqual(store.stats()["referenced"], 1)
            self.assertEqual(store.gc(max_bytes=1)["removed"], 0)
            self.assertEqual(store.gc(max_bytes=1, include_referenced=True)["removed"], 1)
            self.assertIsNone(store.get(ref.id))

    def test_pin_and_gc(self):
        with tempfile.TemporaryDirectory() as temp:
            store = ArtifactStore(Path(temp) / "aif.sqlite3")
            first = store.put("first", session_id="s")
            second = store.put("second", session_id="s")
            store.pin(first.id)
            result = store.gc(max_bytes=1)
            self.assertEqual(result["removed"], 1)
            self.assertEqual(result["ids"], [second.id])
            self.assertIsNotNone(store.get(first.id))
            self.assertIsNone(store.get(second.id))
            self.assertEqual(store.stats()["count"], 1)


if __name__ == "__main__":
    unittest.main()
