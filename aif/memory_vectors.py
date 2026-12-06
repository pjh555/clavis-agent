"""Local vector recall for tiered memory.

No external embedding service is required: a deterministic character-ngram
hashing embedder provides a real vector space with cosine similarity, and an
EmbeddingPort lets a better model (Ollama / remote) replace it later.
"""
from __future__ import annotations

import json
import math
import sqlite3
import threading
import urllib.request
import zlib
from pathlib import Path
from typing import Any, Callable, Protocol

from .sqlite_store import sqlite_connection


class EmbeddingPort(Protocol):
    def embed(self, text: str) -> list[float]: ...


class HashingEmbedding:
    """Deterministic 256-dimension character-trigram hashing embedder."""

    def __init__(self, dim: int = 256):
        self.dim = dim

    def embed(self, text: str) -> list[float]:
        clean = "".join(str(text or "").split()).casefold()
        if not clean:
            return [0.0] * self.dim
        n = 3
        grams = [clean[i:i + n] for i in range(max(1, len(clean) - n + 1))]
        vector = [0.0] * self.dim
        for gram in grams:
            bucket = zlib.crc32(gram.encode("utf-8")) % self.dim
            vector[bucket] += 1.0
        norm = math.sqrt(sum(value * value for value in vector)) or 1.0
        return [value / norm for value in vector]


class SemanticEmbedding:
    """OpenAI-compatible /v1/embeddings provider with deterministic fallback."""

    def __init__(self, *, base_url: str = "", model: str = "", timeout: float = 6,
                 fallback: EmbeddingPort | None = None,
                 http_post: Callable[[str, bytes, dict], bytes] | None = None):
        self.base_url = str(base_url or "").rstrip("/")
        self.model = str(model or "")
        self.timeout = timeout
        self.fallback = fallback or HashingEmbedding()
        self._http_post = http_post

    def status(self) -> dict:
        """Report the active embedding backend without a network call."""
        configured = bool(self.base_url and self.model)
        return {"mode": "remote" if configured else "hashing",
                "configured": configured, "model": self.model if configured else "",
                "base_url": self.base_url if configured else ""}

    def embed(self, text: str) -> list[float]:
        if not self.base_url or not self.model:
            return self.fallback.embed(text)
        payload = json.dumps({"model": self.model, "input": str(text or "")}).encode("utf-8")

        def default_post(url, body, headers):
            request = urllib.request.Request(url, data=body, headers=headers, method="POST")
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                return response.read()

        try:
            post = self._http_post or default_post
            raw = post(self.base_url + "/embeddings", payload,
                       {"Content-Type": "application/json"})
            data = json.loads(raw)
            values = (data.get("data") or [{}])[0].get("embedding") or []
            vector = [float(value) for value in values]
            if not vector:
                return self.fallback.embed(text)
            norm = math.sqrt(sum(value * value for value in vector)) or 1.0
            return [value / norm for value in vector]
        except Exception:
            return self.fallback.embed(text)


def cosine(a: list[float], b: list[float]) -> float:
    if len(a) != len(b):
        return 0.0
    return sum(x * y for x, y in zip(a, b))


class VectorStore:
    def __init__(self, path: str | Path, *, embedder: EmbeddingPort | None = None,
                 db_path: str | Path | None = None):
        self.path = Path(db_path or path).expanduser()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.embedder = embedder or HashingEmbedding()
        self._lock = threading.RLock()
        with self._connect() as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS memory_vectors (
                    memory_id INTEGER PRIMARY KEY,
                    tier TEXT NOT NULL,
                    vector TEXT NOT NULL
                )
            """)
            db.commit()

    def _connect(self):
        return sqlite_connection(self.path)

    def upsert(self, memory_id: int, tier: str, text: str) -> None:
        vector = self.embedder.embed(text)
        with self._lock, self._connect() as db:
            db.execute("INSERT OR REPLACE INTO memory_vectors(memory_id,tier,vector) VALUES(?,?,?)",
                       (int(memory_id), tier, json.dumps(vector)))
            db.commit()

    def search(self, query: str, *, tier: str = "", limit: int = 8,
               threshold: float = 0.12) -> list[tuple[int, float]]:
        target = self.embedder.embed(query)
        clause = "WHERE tier=?" if tier else ""
        params = [tier] if tier else []
        with self._connect() as db:
            rows = db.execute(
                "SELECT memory_id,vector FROM memory_vectors " + clause, params).fetchall()
        scored = [(int(row[0]), cosine(target, json.loads(row[1] or "[]"))) for row in rows]
        return [(mid, score) for mid, score in scored if score >= threshold][:limit]
