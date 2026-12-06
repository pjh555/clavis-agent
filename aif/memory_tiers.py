"""Letta-style tiered memory over the unified memory table.

Core / archival / episodic are namespaces in :class:`MemoryHub`, not separate
databases.  The public API is unchanged so existing callers keep working.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from .memory_hub import MemoryHub
from .memory_vectors import EmbeddingPort, VectorStore


class TieredMemory:
    CORE_LIMIT = 16

    def __init__(self, path: str | Path, *, embedder: EmbeddingPort | None = None):
        self.path = Path(path).expanduser()
        self.hub = MemoryHub(self.path, embedder=embedder)
        self.vectors = VectorStore(self.path, db_path=self.path,
                                   embedder=embedder)

    def _put(self, tier: str, key: str, value: str, source: str,
             confidence: float) -> None:
        memory_id = self.hub.put(
            tier, "memory", key, value, source=source,
            confidence=confidence)
        if tier == "core":
            self.hub.trim("core", self.CORE_LIMIT)
        if memory_id:
            self.vectors.upsert(memory_id, tier, f"{key} {value}")

    def remember_core(self, key: str, value: str, *, source: str = "user",
                      confidence: float = 0.9) -> None:
        self._put("core", key, value, source, confidence)

    def archive(self, key: str, value: str, *, source: str = "observation",
                confidence: float = 0.7) -> None:
        self._put("archival", key, value, source, confidence)

    def episode(self, turn_id: int, summary: str, *, source: str = "interaction",
                confidence: float = 0.8) -> None:
        self._put("episodic", f"turn:{turn_id}", summary, source, confidence)

    def core_facts(self, limit: int | None = None) -> list[dict]:
        rows = self.hub.recent("core", limit=limit or self.CORE_LIMIT)
        return [{"key": row.key, "value": row.value, "source": row.source,
                 "confidence": row.confidence, "ts": int(row.updated_at)}
                for row in rows]

    def recent_episodes(self, limit: int = 8) -> list[dict]:
        rows = self.hub.recent("episodic", limit=limit)
        return [{"key": row.key, "value": row.value, "source": row.source,
                 "ts": int(row.updated_at)} for row in rows]

    def recall(self, query: str, *, tier: str = "", limit: int = 8) -> list[dict]:
        namespaces = (tier,) if tier else ("core", "archival", "episodic")
        rows = self.hub.search(query, namespaces=namespaces, limit=limit)
        return [{"id": row.id, "tier": row.namespace, "key": row.key,
                 "value": row.value, "source": row.source,
                 "confidence": row.confidence, "ts": int(row.updated_at),
                 "score": row.score} for row in rows]

    def recall_vector(self, query: str, *, tier: str = "",
                      limit: int = 8) -> list[dict]:
        hits = self.vectors.search(query, tier=tier, limit=limit)
        out = []
        for memory_id, score in hits:
            row = self.hub.get(memory_id)
            if row is None:
                continue
            out.append({"id": row.id, "tier": row.namespace, "key": row.key,
                        "value": row.value, "source": row.source,
                        "confidence": row.confidence,
                        "ts": int(row.updated_at), "score": round(score, 4)})
        return out[:limit]

    def reflect(self, model_fn, *, min_episodes: int = 4,
                limit: int = 8) -> list[str]:
        episodes = self.recent_episodes(limit)
        if len(episodes) < min_episodes:
            return []
        lines = "\n".join(f"- {item['value']}" for item in episodes)
        prompt = (
            "下面是一段时间内发生的事情。提炼 1-3 条更一般、可复用的心得或规律，"
            "不要复述原文，不要编造。每行一条，不超过 40 字。\n" + lines)
        try:
            result = model_fn(prompt, max_tokens=160, temperature=0.3,
                              surface="reflection")
            text = result.get("text") if isinstance(result, dict) else str(result or "")
        except Exception:
            return []
        insights = [line.strip("- ").strip() for line in str(text or "").splitlines()
                    if line.strip()][:3]
        for insight in insights:
            self.archive("reflection:" + insight[:40], insight,
                         source="reflection", confidence=0.75)
        return insights

    def snapshot(self) -> dict:
        counts = {tier: self.hub.count(tier)
                  for tier in ("core", "archival", "episodic")}
        return {"core": self.core_facts(), "counts": counts,
                "recent_episodes": self.recent_episodes(4)}
