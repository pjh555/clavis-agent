"""One durable memory framework for facts, episodes, plans and experience.

All memory kinds use the same record shape, the same SQLite table, and the
same retrieval API.  A namespace is a *view* over this store, not another
memory system:

* ``context``  - extracted user facts/preferences/entities and last answers;
* ``core`` / ``archival`` / ``episodic`` - Letta-style tiers;
* ``plan``     - successful/failed procedural cases;
* ``trajectory`` - replayable agent trajectories;
* ``knowledge`` - longer-lived user knowledge facts.

The hub deliberately keeps retrieval local and inspectable (FTS5 plus a
CJK-friendly LIKE fallback).  Semantic vectors can index the same record ids.
"""
from __future__ import annotations

import json
import math
import re
import sqlite3
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Mapping

from .sqlite_store import sqlite_connection
from .memory_vectors import EmbeddingPort, VectorStore

_SCHEMA = """
CREATE TABLE IF NOT EXISTS memory_records (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    namespace TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT '',
    key TEXT NOT NULL DEFAULT '',
    value TEXT NOT NULL DEFAULT '',
    session_id TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL DEFAULT '',
    confidence REAL NOT NULL DEFAULT 0.7,
    meta TEXT NOT NULL DEFAULT '{}',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    UNIQUE(namespace, session_id, kind, key)
);
CREATE INDEX IF NOT EXISTS idx_memory_records_ns
    ON memory_records(namespace, updated_at);
CREATE INDEX IF NOT EXISTS idx_memory_records_session
    ON memory_records(session_id, updated_at);
CREATE VIRTUAL TABLE IF NOT EXISTS memory_records_fts USING fts5(
    namespace, kind, key, value, session_id,
    content='memory_records', content_rowid='id'
);
CREATE TRIGGER IF NOT EXISTS memory_records_ai AFTER INSERT ON memory_records BEGIN
  INSERT INTO memory_records_fts(rowid, namespace, kind, key, value, session_id)
  VALUES (new.id, new.namespace, new.kind, new.key, new.value, new.session_id);
END;
CREATE TRIGGER IF NOT EXISTS memory_records_ad AFTER DELETE ON memory_records BEGIN
  DELETE FROM memory_records_fts WHERE rowid = old.id;
END;
CREATE TRIGGER IF NOT EXISTS memory_records_au AFTER UPDATE ON memory_records BEGIN
  DELETE FROM memory_records_fts WHERE rowid = old.id;
  INSERT INTO memory_records_fts(rowid, namespace, kind, key, value, session_id)
  VALUES (new.id, new.namespace, new.kind, new.key, new.value, new.session_id);
END;
CREATE TABLE IF NOT EXISTS memory_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL DEFAULT ''
);
"""

_TERM = re.compile(r"[a-zA-Z0-9_]{2,}|[\u4e00-\u9fff]")


@dataclass(frozen=True)
class MemoryRecord:
    id: int
    namespace: str
    kind: str
    key: str
    value: str
    session_id: str = ""
    source: str = ""
    confidence: float = 0.7
    meta: dict[str, Any] = field(default_factory=dict)
    created_at: float = 0.0
    updated_at: float = 0.0
    score: float = 0.0

    def as_dict(self) -> dict[str, Any]:
        return {"id": self.id, "namespace": self.namespace, "kind": self.kind,
                "key": self.key, "value": self.value,
                "session_id": self.session_id, "source": self.source,
                "confidence": round(self.confidence, 3),
                "meta": dict(self.meta), "created_at": self.created_at,
                "updated_at": self.updated_at, "score": self.score}


class MemoryHub:
    def __init__(self, path: str | Path,
                 *, embedder: EmbeddingPort | None = None):
        self.path = Path(path).expanduser()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.vectors = VectorStore(self.path, db_path=self.path,
                                   embedder=embedder)
        with sqlite_connection(self.path) as db:
            db.executescript(_SCHEMA)
            db.commit()
        self._migrate_legacy()

    def _migrate_legacy(self) -> None:
        """Copy old per-feature tables into the unified record table once.

        The old tables are left intact for rollback; ``INSERT OR IGNORE`` and
        the unique record key make this idempotent.  This is the migration path
        for users who already have conversation, tier, plan, trajectory or
        knowledge databases from earlier builds.
        """
        with sqlite_connection(self.path, rows=True) as db:
            migrated = db.execute(
                "SELECT value FROM memory_meta WHERE key='legacy_migrated'"
            ).fetchone()
            if migrated is not None:
                return
            tables = {str(row["name"]) for row in db.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}
            if "memories" in tables:
                for row in db.execute("SELECT * FROM memories").fetchall():
                    db.execute(
                        "INSERT OR IGNORE INTO memory_records(namespace,kind,key,"
                        "value,session_id,source,confidence,meta,created_at,updated_at) "
                        "VALUES('context',?,?,?,?,?,?,?,?,?)",
                        (str(row["kind"] or ""), str(row["key"] or ""),
                         str(row["value"] or ""), str(row["session_id"] or ""),
                         "legacy-event-store", 0.7, str(row["meta"] or "{}"),
                         float(row["created_at"] or time.time()),
                         float(row["updated_at"] or time.time())))
            if "memory_tiers" in tables:
                for row in db.execute("SELECT * FROM memory_tiers").fetchall():
                    db.execute(
                        "INSERT OR IGNORE INTO memory_records(namespace,kind,key,"
                        "value,session_id,source,confidence,meta,created_at,updated_at) "
                        "VALUES(?, 'memory', ?, ?, '', ?, ?, '{}', ?, ?)",
                        (str(row["tier"] or ""), str(row["key"] or ""),
                         str(row["value"] or ""), str(row["source"] or ""),
                         float(row["confidence"] or 0.7),
                         float(row["ts"] or time.time()),
                         float(row["ts"] or time.time())))
            if "plan_memory" in tables:
                for row in db.execute("SELECT * FROM plan_memory").fetchall():
                    key = f"{row['signature']}|{row['plan_hash']}"
                    meta = json.dumps({
                        "goal": str(row["goal"] or ""),
                        "signature": str(row["signature"] or ""),
                        "tools_hash": str(row["tools_hash"] or ""),
                        "plan_hash": str(row["plan_hash"] or ""),
                        "success_count": int(row["success_count"] or 0),
                        "failure_count": int(row["failure_count"] or 0),
                        "last_status": str(row["last_status"] or ""),
                        "latency_ms": int(row["latency_ms"] or 0),
                        "created_at": float(row["created_at"] or time.time()),
                    }, ensure_ascii=False)
                    db.execute(
                        "INSERT OR IGNORE INTO memory_records(namespace,kind,key,"
                        "value,session_id,source,confidence,meta,created_at,updated_at) "
                        "VALUES('plan','case',?,?,'','legacy-plan-memory',0.7,?,?,?)",
                        (key, str(row["plan_json"] or "{}"), meta,
                         float(row["created_at"] or time.time()),
                         float(row["updated_at"] or time.time())))
            if "agent_trajectories" in tables:
                for row in db.execute("SELECT * FROM agent_trajectories").fetchall():
                    value = json.dumps({
                        "record_id": str(row["record_id"] or ""),
                        "agent_key": str(row["agent_key"] or ""),
                        "goal": str(row["goal"] or ""),
                        "steps": _loads(row["steps"], []),
                        "outcome": _loads(row["outcome"], {}),
                        "created_at": float(row["created_at"] or time.time()),
                    }, ensure_ascii=False)
                    db.execute(
                        "INSERT OR IGNORE INTO memory_records(namespace,kind,key,"
                        "value,session_id,source,confidence,meta,created_at,updated_at) "
                        "VALUES('trajectory','agent',?,?,'','legacy-trajectory',0.8,'{}',?,?)",
                        (str(row["record_id"] or ""), value,
                         float(row["created_at"] or time.time()),
                         float(row["created_at"] or time.time())))
            if "facts" in tables:
                columns = {str(row["name"]) for row in db.execute(
                    "PRAGMA table_info(facts)")}
                if {"domain", "value"}.issubset(columns):
                    for row in db.execute("SELECT * FROM facts").fetchall():
                        db.execute(
                            "INSERT OR IGNORE INTO memory_records(namespace,kind,key,"
                            "value,session_id,source,confidence,meta,created_at,updated_at) "
                            "VALUES('knowledge',?,?,?,'',?,?,?,?,?)",
                            (str(row["domain"] or "general"),
                             str(row["value"] or ""), str(row["value"] or ""),
                             str(row["source"] or "legacy-knowledge"),
                             float(row["confidence"] or 0.7),
                             json.dumps({"domain": str(row["domain"] or "general"),
                                         "created_ts": int(row["created_ts"] or 0)},
                                        ensure_ascii=False),
                             float(row["created_ts"] or time.time()),
                             float(row["updated_ts"] or time.time())))
            db.execute(
                "INSERT OR REPLACE INTO memory_meta(key,value) "
                "VALUES('legacy_migrated',?)", (str(time.time()),))
            db.commit()

    def put(self, namespace: str, kind: str, key: str, value: str, *,
            session_id: str = "", source: str = "", confidence: float = 0.7,
            meta: Mapping[str, Any] | None = None) -> int:
        namespace = str(namespace or "general")
        kind = str(kind or "")
        key = str(key or "")
        value = str(value or "")
        session_id = str(session_id or "")
        now = time.time()
        payload = json.dumps(dict(meta or {}), ensure_ascii=False, default=str)
        with sqlite_connection(self.path, rows=True) as db:
            db.execute(
                "INSERT INTO memory_records(namespace,kind,key,value,session_id,"
                "source,confidence,meta,created_at,updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(namespace,session_id,kind,key) DO UPDATE SET "
                "value=CASE WHEN excluded.confidence >= memory_records.confidence "
                "THEN excluded.value ELSE memory_records.value END,"
                "source=CASE WHEN excluded.confidence >= memory_records.confidence "
                "THEN excluded.source ELSE memory_records.source END,"
                "confidence=MAX(memory_records.confidence,excluded.confidence),"
                "meta=CASE WHEN excluded.confidence >= memory_records.confidence "
                "THEN excluded.meta ELSE memory_records.meta END,"
                "updated_at=excluded.updated_at",
                (namespace, kind, key, value, session_id, str(source or ""),
                 float(confidence), payload, now, now))
            row = db.execute(
                "SELECT id FROM memory_records WHERE namespace=? AND session_id=? "
                "AND kind=? AND key=?",
                (namespace, session_id, kind, key)).fetchone()
            record_id = int(row["id"] if row is not None else 0)
            db.commit()
        if record_id:
            try:
                self.vectors.upsert(record_id, namespace, f"{key} {value}")
            except Exception:
                pass
        return record_id

    def get(self, record_id: int) -> MemoryRecord | None:
        with sqlite_connection(self.path, rows=True) as db:
            row = db.execute("SELECT * FROM memory_records WHERE id=?",
                             (int(record_id),)).fetchone()
        return _record(row) if row is not None else None

    def get_by_key(self, namespace: str, kind: str, key: str, *,
                   session_id: str = "") -> MemoryRecord | None:
        with sqlite_connection(self.path, rows=True) as db:
            row = db.execute(
                "SELECT * FROM memory_records WHERE namespace=? AND session_id=? "
                "AND kind=? AND key=?",
                (str(namespace), str(session_id), str(kind), str(key))).fetchone()
        return _record(row) if row is not None else None

    def update(self, record_id: int, *, value: str | None = None,
               confidence: float | None = None,
               meta: Mapping[str, Any] | None = None) -> bool:
        fields = ["updated_at=?"]
        values: list[Any] = [time.time()]
        if value is not None:
            fields.append("value=?")
            values.append(str(value))
        if confidence is not None:
            fields.append("confidence=?")
            values.append(float(confidence))
        if meta is not None:
            fields.append("meta=?")
            values.append(json.dumps(dict(meta), ensure_ascii=False,
                                     default=str))
        values.append(int(record_id))
        with sqlite_connection(self.path) as db:
            cursor = db.execute(
                f"UPDATE memory_records SET {','.join(fields)} WHERE id=?",
                tuple(values))
            db.commit()
            return cursor.rowcount == 1

    def search(self, query: str, *, namespaces: Iterable[str] = (),
               kinds: Iterable[str] = (), session_id: str = "",
               exact_session: bool = False,
               limit: int = 8) -> list[MemoryRecord]:
        needle = str(query or "").strip()
        limit = max(1, int(limit))
        ns_list = [str(item) for item in namespaces if str(item)]
        kind_list = [str(item) for item in kinds if str(item)]
        filters = []
        params: list[Any] = []
        if ns_list:
            filters.append("m.namespace IN (" + ",".join("?" for _ in ns_list) + ")")
            params.extend(ns_list)
        if kind_list:
            filters.append("m.kind IN (" + ",".join("?" for _ in kind_list) + ")")
            params.extend(kind_list)
        if session_id or exact_session:
            filters.append("m.session_id=?")
            params.append(session_id)
        base = (" AND ".join(filters)) if filters else "1=1"
        rows: list[sqlite3.Row] = []
        with sqlite_connection(self.path, rows=True) as db:
            if needle:
                terms = _terms(needle)
                match = " OR ".join('"' + term.replace('"', ' ') + '"'
                                    for term in terms[:8])
                if match:
                    try:
                        rows = db.execute(
                            "SELECT m.*, bm25(memory_records_fts) AS score "
                            "FROM memory_records_fts f JOIN memory_records m "
                            "ON m.id=f.rowid WHERE memory_records_fts MATCH ? AND "
                            + base + " ORDER BY score LIMIT ?",
                            [match] + params + [limit]).fetchall()
                    except sqlite3.OperationalError:
                        rows = []
                if not rows:
                    terms = _terms(needle, width=1)
                    clauses = []
                    like_params: list[Any] = []
                    for term in terms[:8]:
                        clauses.append("(m.key LIKE ? OR m.value LIKE ?)")
                        like_params.extend([f"%{term}%", f"%{term}%"])
                    if clauses:
                        rows = db.execute(
                            "SELECT m.* FROM memory_records m WHERE ("
                            + " OR ".join(clauses) + ") AND " + base
                            + " ORDER BY m.confidence DESC, m.updated_at DESC LIMIT ?",
                            like_params + params + [limit]).fetchall()
            else:
                rows = db.execute(
                    "SELECT m.* FROM memory_records m WHERE " + base
                    + " ORDER BY m.updated_at DESC LIMIT ?",
                    params + [limit]).fetchall()
        # Hybrid ranking: lexical evidence + optional dense similarity +
        # recency + confidence + declared importance.  The lexical path still
        # works without an embedding model, so this is safe offline.
        vector_scores: dict[int, float] = {}
        if needle:
            try:
                for record_id, value in self.vectors.search(
                        needle, limit=max(limit * 4, 20), threshold=0.35):
                    vector_scores[int(record_id)] = max(0.0, min(1.0, float(value)))
            except Exception:
                vector_scores = {}
        by_id: dict[int, MemoryRecord] = {}
        lexical: dict[int, float] = {}
        for row in rows:
            record = _record(row)
            by_id[record.id] = record
            if "score" in row.keys():
                raw = abs(float(row["score"] or 0.0))
                lexical[record.id] = 1.0 / (1.0 + raw)
            else:
                lexical[record.id] = 0.5
        if vector_scores:
            for record_id in vector_scores:
                if record_id in by_id:
                    continue
                record = self.get(record_id)
                if record is None:
                    continue
                if ns_list and record.namespace not in ns_list:
                    continue
                if kind_list and record.kind not in kind_list:
                    continue
                if (session_id or exact_session) and record.session_id != session_id:
                    continue
                by_id[record_id] = record
        now = time.time()
        for record_id, record in by_id.items():
            age_days = max(0.0, (now - float(record.updated_at or now)) / 86400.0)
            recency = math.exp(-age_days / 30.0)
            importance = 0.5
            try:
                importance = max(0.0, min(1.0, float(record.meta.get("importance", 0.5))))
            except (TypeError, ValueError):
                pass
            lex = lexical.get(record_id, 0.0)
            vec = vector_scores.get(record_id, 0.0)
            if vector_scores:
                score = (0.40 * lex + 0.35 * vec + 0.10 * recency
                         + 0.10 * max(0.0, min(1.0, record.confidence))
                         + 0.05 * importance)
            else:
                score = (0.65 * lex + 0.15 * recency
                         + 0.15 * max(0.0, min(1.0, record.confidence))
                         + 0.05 * importance)
            by_id[record_id] = MemoryRecord(
                **{**record.__dict__, "score": round(score, 6)})
        result = sorted(by_id.values(), key=lambda item: item.score, reverse=True)
        return result[:limit]

    def recent(self, namespace: str = "", *, kinds: Iterable[str] = (),
               session_id: str = "", limit: int = 20) -> list[MemoryRecord]:
        return self.search("", namespaces=(namespace,) if namespace else (),
                           kinds=kinds, session_id=session_id, limit=limit)

    def export_records(self, *, namespaces: Iterable[str] = (),
                       limit: int = 10000) -> list[dict[str, Any]]:
        wanted = {str(item) for item in namespaces}
        with sqlite_connection(self.path, rows=True) as db:
            if wanted:
                marks = ",".join("?" for _ in wanted)
                rows = db.execute(
                    f"SELECT * FROM memory_records WHERE namespace IN ({marks}) "
                    "ORDER BY updated_at DESC LIMIT ?",
                    (*sorted(wanted), max(1, int(limit)))).fetchall()
            else:
                rows = db.execute(
                    "SELECT * FROM memory_records ORDER BY updated_at DESC LIMIT ?",
                    (max(1, int(limit)),)).fetchall()
        return [{"namespace": row["namespace"], "kind": row["kind"],
                 "key": row["key"], "value": row["value"],
                 "session_id": row["session_id"], "source": row["source"],
                 "confidence": float(row["confidence"] or 0.7),
                 "meta": _loads(row["meta"], {}),
                 "created_at": float(row["created_at"] or 0),
                 "updated_at": float(row["updated_at"] or 0)}
                for row in rows]

    def import_records(self, records: Iterable[Mapping[str, Any]], *,
                       overwrite: bool = False) -> dict[str, int]:
        imported = skipped = conflicts = 0
        for raw in records or ():
            if not isinstance(raw, Mapping):
                skipped += 1
                continue
            namespace = str(raw.get("namespace") or "general")
            kind = str(raw.get("kind") or "")
            key = str(raw.get("key") or "")
            value = str(raw.get("value") or "")
            session_id = str(raw.get("session_id") or "")
            confidence = float(raw.get("confidence") or 0.7)
            existing = self.get_by_key(namespace, kind, key,
                                       session_id=session_id)
            if existing is not None and not overwrite and (
                    float(existing.confidence) > confidence):
                conflicts += 1
                continue
            self.put(namespace, kind, key, value,
                     session_id=session_id,
                     source=str(raw.get("source") or "memory-import"),
                     confidence=confidence,
                     meta=dict(raw.get("meta") or {}))
            imported += 1
        return {"imported": imported, "skipped": skipped,
                "conflicts": conflicts}

    def expire(self, *, default_ttl_days: float = 0.0,
               now: float | None = None) -> int:
        """Delete records whose meta explicitly declares an expired TTL."""
        current = time.time() if now is None else float(now)
        removed = 0
        with sqlite_connection(self.path, rows=True) as db:
            rows = db.execute(
                "SELECT id,meta,updated_at FROM memory_records").fetchall()
            for row in rows:
                meta = _loads(row["meta"], {})
                if not isinstance(meta, dict):
                    continue
                expires = meta.get("expires_at")
                ttl = meta.get("ttl_days", default_ttl_days)
                expired = False
                if expires is not None:
                    try:
                        expired = float(expires) <= current
                    except (TypeError, ValueError):
                        expired = False
                elif ttl:
                    try:
                        expired = float(row["updated_at"] or 0) + float(ttl) * 86400 <= current
                    except (TypeError, ValueError):
                        expired = False
                if expired:
                    db.execute("DELETE FROM memory_records WHERE id=?",
                               (int(row["id"]),))
                    removed += 1
        return removed

    def count(self, namespace: str = "") -> int:
        with sqlite_connection(self.path, rows=True) as db:
            if namespace:
                row = db.execute(
                    "SELECT COUNT(*) AS n FROM memory_records WHERE namespace=?",
                    (namespace,)).fetchone()
            else:
                row = db.execute("SELECT COUNT(*) AS n FROM memory_records").fetchone()
        return int(row["n"] if row is not None else 0)

    def trim(self, namespace: str, limit: int) -> None:
        with sqlite_connection(self.path) as db:
            rows = db.execute(
                "SELECT id FROM memory_records WHERE namespace=? "
                "ORDER BY updated_at DESC", (namespace,)).fetchall()
            for row in rows[max(1, int(limit)):]:
                db.execute("DELETE FROM memory_records WHERE id=?", (row[0],))
            db.commit()

    def delete(self, record_id: int) -> bool:
        with sqlite_connection(self.path) as db:
            cursor = db.execute("DELETE FROM memory_records WHERE id=?",
                                (int(record_id),))
            db.commit()
            return cursor.rowcount == 1

    def consolidate(self, namespace: str = "", *, max_records: int = 500,
                    min_confidence: float = 0.15,
                    min_age_days: float = 30.0,
                    dry_run: bool = False) -> dict:
        """Bounded, explicit memory consolidation.

        Low-confidence old records are removed first; if a namespace is still
        over budget, the least important/oldest records are dropped.  This is
        deliberately a maintenance action, not an implicit write path.
        """
        now = time.time()
        with sqlite_connection(self.path, rows=True) as db:
            where = " WHERE namespace=?" if namespace else ""
            params = [namespace] if namespace else []
            rows = db.execute(
                "SELECT id,namespace,confidence,meta,updated_at FROM "
                "memory_records" + where + " ORDER BY updated_at DESC",
                params).fetchall()
            remove_ids: list[int] = []
            for row in rows:
                age_days = max(0.0, (now - float(row["updated_at"] or now)) / 86400.0)
                if (age_days >= float(min_age_days)
                        and float(row["confidence"] or 0.0) < float(min_confidence)):
                    remove_ids.append(int(row["id"]))
            # Re-read after confidence pruning; keep the highest-value tail.
            remaining_rows = [row for row in rows if int(row["id"]) not in set(remove_ids)]
            keep = max(1, int(max_records))
            def value(row):
                try:
                    importance = float(json.loads(row["meta"] or "{}").get("importance", 0.5))
                except (TypeError, ValueError):
                    importance = 0.5
                return (importance, float(row["updated_at"] or 0.0))
            if len(remaining_rows) > keep:
                remove_ids.extend(int(row["id"]) for row in
                                  sorted(remaining_rows, key=value)[:-keep])
            if not dry_run:
                for record_id in set(remove_ids):
                    db.execute("DELETE FROM memory_records WHERE id=?", (record_id,))
                db.commit()
            remaining = db.execute(
                "SELECT COUNT(*) AS n FROM memory_records" + where, params
            ).fetchone()["n"]
        return {"removed": 0 if dry_run else len(set(remove_ids)),
                "candidates": len(set(remove_ids)),
                "remaining": int(remaining or 0), "dry_run": bool(dry_run)}


def _record(row: Mapping[str, Any]) -> MemoryRecord:
    return MemoryRecord(
        id=int(row["id"]), namespace=str(row["namespace"]),
        kind=str(row["kind"]), key=str(row["key"]),
        value=str(row["value"]), session_id=str(row["session_id"]),
        source=str(row["source"]), confidence=float(row["confidence"]),
        meta=_json(str(row["meta"] or "{}"), {}),
        created_at=float(row["created_at"]), updated_at=float(row["updated_at"]),
    )


def _json(value: str, default: Any) -> Any:
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return default


def _loads(value: Any, default: Any) -> Any:
    try:
        return json.loads(value) if isinstance(value, str) else (
            value if value is not None else default)
    except (TypeError, ValueError):
        return default


def _terms(query: str, *, width: int = 2) -> list[str]:
    text = str(query or "")
    terms = []
    if width == 1:
        # CJK characters are usually not whitespace-delimited; use a compact
        # character window for fallback matching.
        terms.extend(ch for ch in text if "\u4e00" <= ch <= "\u9fff")
    terms.extend(match.group(0) for match in _TERM.finditer(text))
    seen = set()
    out = []
    for term in terms:
        if term and term not in seen:
            seen.add(term)
            out.append(term)
    return out
