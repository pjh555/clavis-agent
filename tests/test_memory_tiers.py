from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from aif.memory_tiers import TieredMemory
from aif.memory_vectors import SemanticEmbedding


class TieredMemoryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.memory = TieredMemory(Path(self.temp.name) / "memory.sqlite3")

    def tearDown(self):
        self.temp.cleanup()

    def test_embedding_status_reports_backend(self):
        hashing = SemanticEmbedding().status()
        self.assertEqual(hashing["mode"], "hashing")
        self.assertFalse(hashing["configured"])
        remote = SemanticEmbedding(base_url="http://127.0.0.1:1/v1",
                                   model="embed-small").status()
        self.assertEqual(remote["mode"], "remote")
        self.assertTrue(remote["configured"])
        self.assertEqual(remote["model"], "embed-small")

    def test_core_is_bounded(self):
        for index in range(25):
            self.memory.remember_core(f"k{index}", f"v{index}")
        self.assertLessEqual(len(self.memory.core_facts()), TieredMemory.CORE_LIMIT)

    def test_fts_recall_and_cjk_fallback(self):
        self.memory.archive("game", "王者荣耀 新手攻略")
        self.memory.archive("music", "许嵩 素颜")
        self.assertEqual(len(self.memory.recall("王者荣耀")), 1)
        self.assertEqual(len(self.memory.recall("素颜")), 1)

    def test_episodes_and_reflection(self):
        for index in range(5):
            self.memory.episode(index, f"第{index}次打开了王者荣耀并查看战绩")
        insights = self.memory.reflect(
            lambda prompt, **kwargs: {"text": "你常在晚上查看战绩\n关注对局质量而非连胜"})
        self.assertEqual(len(insights), 2)
        self.assertEqual(len(self.memory.recall("连胜")), 1)

    def test_reflection_needs_enough_episodes(self):
        self.memory.episode(1, "一件事")
        self.assertEqual(self.memory.reflect(lambda *a, **k: {"text": "不该被调用"}), [])

    def test_vector_recall_finds_related_memory(self):
        self.memory.archive("game", "王者荣耀 新手攻略 推塔")
        self.memory.archive("music", "许嵩 素颜 歌词")
        hits = self.memory.recall_vector("王者荣耀 怎么玩")
        self.assertTrue(hits)
        self.assertIn("王者", hits[0]["value"])

    def test_semantic_embedding_uses_provider_and_falls_back(self):
        from aif.memory_vectors import SemanticEmbedding

        provider = SemanticEmbedding(
            base_url="http://localhost:11434/v1", model="nomic-embed-text",
            http_post=lambda url, body, headers: json.dumps(
                {"data": [{"embedding": [1.0, 0.0, 0.0]}]}).encode())
        vector = provider.embed("你好")
        self.assertEqual(vector, [1.0, 0.0, 0.0])

        failing = SemanticEmbedding(
            base_url="http://localhost:11434/v1", model="x",
            http_post=lambda *a, **k: (_ for _ in ()).throw(RuntimeError("offline")))
        self.assertEqual(len(failing.embed("你好")), 256)

    def test_snapshot_shape(self):
        self.memory.remember_core("k", "v")
        snap = self.memory.snapshot()
        self.assertIn("core", snap)
        self.assertIn("counts", snap)
        self.assertIn("recent_episodes", snap)


if __name__ == "__main__":
    unittest.main()
