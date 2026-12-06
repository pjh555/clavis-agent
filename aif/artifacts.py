"""Durable large-tool-output storage referenced from compacted context.

The model should not need to keep a 1 MB DOM dump or page body in its context.
Large results are stored once and replaced by a small receipt with an
``artifact_id``.  The model can call ``read_artifact`` when it actually needs
the full payload again.
"""
from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

from .sqlite_store import sqlite_connection

MAX_ARTIFACT_CHARS = 4_000_000


@dataclass(frozen=True)
class ArtifactRef:
    id: str
    capability: str
    bytes: int
    truncated: bool
    preview: str

    def as_dict(self) -> dict[str, Any]:
        return {"artifact_id": self.id, "capability": self.capability,
                "bytes": self.bytes, "truncated": self.truncated,
                "preview": self.preview}


class ArtifactStore:
    def __init__(self, path: str | Path):
        self.path = Path(path).expanduser()
        self._ensure()

    def _ensure(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with sqlite_connection(self.path) as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS artifacts (
                    artifact_id TEXT PRIMARY KEY,
                    session_id TEXT NOT NULL DEFAULT '',
                    task_id TEXT NOT NULL DEFAULT '',
                    capability TEXT NOT NULL DEFAULT '',
                    media_type TEXT NOT NULL DEFAULT 'text/plain',
                    size INTEGER NOT NULL DEFAULT 0,
                    sha256 TEXT NOT NULL DEFAULT '',
                    text TEXT NOT NULL DEFAULT '',
                    truncated INTEGER NOT NULL DEFAULT 0,
                    last_access_ts REAL NOT NULL DEFAULT 0,
                    access_count INTEGER NOT NULL DEFAULT 0,
                    pinned INTEGER NOT NULL DEFAULT 0,
                    created_ts REAL NOT NULL
                )
            """)
            db.execute("""
                CREATE INDEX IF NOT EXISTS artifacts_session
                ON artifacts(session_id, created_ts)
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS artifact_refs (
                    artifact_id TEXT NOT NULL,
                    owner_type TEXT NOT NULL,
                    owner_id TEXT NOT NULL,
                    created_ts REAL NOT NULL,
                    PRIMARY KEY(artifact_id, owner_type, owner_id)
                )
            """)
            db.execute("""
                CREATE INDEX IF NOT EXISTS artifact_refs_owner
                ON artifact_refs(owner_type, owner_id)
            """)
            columns = {row[1] for row in db.execute(
                "PRAGMA table_info(artifacts)").fetchall()}
            for name, definition in (
                    ("last_access_ts", "REAL NOT NULL DEFAULT 0"),
                    ("access_count", "INTEGER NOT NULL DEFAULT 0"),
                    ("pinned", "INTEGER NOT NULL DEFAULT 0")):
                if name not in columns:
                    db.execute(f"ALTER TABLE artifacts ADD COLUMN {name} {definition}")

    @staticmethod
    def _text(value: Any) -> str:
        if isinstance(value, str):
            return value
        return json.dumps(value, ensure_ascii=False, default=str)

    def put(self, value: Any, *, session_id: str = "", task_id: str = "",
            capability: str = "", media_type: str = "text/plain") -> ArtifactRef:
        text = self._text(value)
        raw = text.encode("utf-8", "replace")
        digest = hashlib.sha256(raw).hexdigest()
        artifact_id = "art_" + digest[:20]
        truncated = len(text) > MAX_ARTIFACT_CHARS
        stored = text[:MAX_ARTIFACT_CHARS] if truncated else text
        preview = text[:1200]
        with sqlite_connection(self.path) as db:
            db.execute(
                "INSERT INTO artifacts(artifact_id,session_id,task_id,capability,"
                "media_type,size,sha256,text,truncated,last_access_ts,"
                "access_count,pinned,created_ts) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,0,0,?) ON CONFLICT(artifact_id) DO UPDATE SET "
                "session_id=excluded.session_id,task_id=excluded.task_id,"
                "capability=excluded.capability,size=excluded.size,"
                "truncated=excluded.truncated,last_access_ts=excluded.last_access_ts",
                (artifact_id, str(session_id or ""), str(task_id or ""),
                 str(capability or ""), str(media_type or "text/plain"),
                 len(raw), digest, stored, 1 if truncated else 0,
                 time.time(), time.time()))
        return ArtifactRef(artifact_id, str(capability or ""), len(raw),
                           truncated, preview)

    def get(self, artifact_id: str, *, offset: int = 0,
            limit: int = 200_000) -> dict[str, Any] | None:
        with sqlite_connection(self.path, rows=True) as db:
            row = db.execute(
                "SELECT * FROM artifacts WHERE artifact_id=?",
                (str(artifact_id),)).fetchone()
        if row is None:
            return None
        text = str(row["text"] or "")
        with sqlite_connection(self.path) as db:
            db.execute(
                "UPDATE artifacts SET last_access_ts=?, access_count=access_count+1 "
                "WHERE artifact_id=?", (time.time(), str(artifact_id)))
        start = max(0, int(offset))
        end = min(len(text), start + max(1, int(limit)))
        return {
            "artifact_id": str(row["artifact_id"]),
            "capability": str(row["capability"] or ""),
            "size": int(row["size"] or 0),
            "sha256": str(row["sha256"] or ""),
            "truncated": bool(row["truncated"]),
            "pinned": bool(row["pinned"]),
            "offset": start,
            "next_offset": end if end < len(text) else 0,
            "text": text[start:end],
        }

    def list(self, *, session_id: str = "", limit: int = 50) -> list[dict[str, Any]]:
        with sqlite_connection(self.path, rows=True) as db:
            columns = ("artifact_id,capability,size,truncated,pinned,"
                       "access_count,created_ts")
            if session_id:
                rows = db.execute(
                    f"SELECT {columns} FROM artifacts WHERE session_id=? "
                    "ORDER BY created_ts DESC LIMIT ?",
                    (str(session_id), max(1, int(limit)))).fetchall()
            else:
                rows = db.execute(
                    f"SELECT {columns} FROM artifacts ORDER BY created_ts DESC "
                    "LIMIT ?", (max(1, int(limit)),)).fetchall()
        return [dict(row) for row in rows]

    def retain(self, artifact_id: str, owner_type: str, owner_id: str) -> int:
        with sqlite_connection(self.path) as db:
            db.execute(
                "INSERT OR IGNORE INTO artifact_refs(artifact_id,owner_type,"
                "owner_id,created_ts) VALUES(?,?,?,?)",
                (str(artifact_id), str(owner_type), str(owner_id), time.time()))
            row = db.execute(
                "SELECT COUNT(*) FROM artifact_refs WHERE artifact_id=?",
                (str(artifact_id),)).fetchone()
        return int(row[0] or 0)

    def release(self, artifact_id: str, owner_type: str, owner_id: str) -> int:
        with sqlite_connection(self.path) as db:
            db.execute(
                "DELETE FROM artifact_refs WHERE artifact_id=? AND owner_type=? "
                "AND owner_id=?",
                (str(artifact_id), str(owner_type), str(owner_id)))
            row = db.execute(
                "SELECT COUNT(*) FROM artifact_refs WHERE artifact_id=?",
                (str(artifact_id),)).fetchone()
        return int(row[0] or 0)

    def release_owner(self, owner_type: str, owner_id: str) -> int:
        with sqlite_connection(self.path) as db:
            cursor = db.execute(
                "DELETE FROM artifact_refs WHERE owner_type=? AND owner_id=?",
                (str(owner_type), str(owner_id)))
        return int(cursor.rowcount or 0)

    def refs(self, artifact_id: str) -> list[dict]:
        with sqlite_connection(self.path, rows=True) as db:
            rows = db.execute(
                "SELECT owner_type,owner_id,created_ts FROM artifact_refs "
                "WHERE artifact_id=? ORDER BY created_ts", (str(artifact_id),)).fetchall()
        return [dict(row) for row in rows]

    def pin(self, artifact_id: str, pinned: bool = True) -> bool:
        with sqlite_connection(self.path) as db:
            cursor = db.execute(
                "UPDATE artifacts SET pinned=? WHERE artifact_id=?",
                (1 if pinned else 0, str(artifact_id)))
        return cursor.rowcount == 1

    def stats(self) -> dict[str, Any]:
        with sqlite_connection(self.path, rows=True) as db:
            row = db.execute(
                "SELECT COUNT(*) AS count, COALESCE(SUM(size),0) AS bytes, "
                "COALESCE(SUM(truncated),0) AS truncated FROM artifacts").fetchone()
            refs = db.execute(
                "SELECT COUNT(DISTINCT artifact_id) AS referenced FROM artifact_refs"
            ).fetchone()
        return {"count": int(row["count"] or 0), "bytes": int(row["bytes"] or 0),
                "truncated": int(row["truncated"] or 0),
                "referenced": int(refs["referenced"] or 0)}

    def gc(self, *, max_age_days: float = 0.0, max_count: int = 0,
           max_bytes: int = 0, keep_pinned: bool = True,
           include_referenced: bool = False,
           dry_run: bool = False) -> dict[str, Any]:
        """Delete old or excess unreferenced artifacts, keeping pinned rows."""
        now = time.time()
        where = "WHERE pinned=0" if keep_pinned else ""
        with sqlite_connection(self.path, rows=True) as db:
            rows = db.execute(
                f"SELECT a.artifact_id,a.size,a.created_ts,a.last_access_ts, "
                f"COUNT(r.owner_id) AS refs FROM artifacts a "
                f"LEFT JOIN artifact_refs r ON r.artifact_id=a.artifact_id "
                f"{where} GROUP BY a.artifact_id "
                "ORDER BY COALESCE(a.last_access_ts,a.created_ts) ASC").fetchall()
        remove: list[str] = []
        bytes_removed = 0
        cutoff = now - max(0.0, float(max_age_days)) * 86400 if max_age_days else 0
        for index, row in enumerate(rows):
            artifact_id = str(row["artifact_id"])
            if int(row["refs"] or 0) and not include_referenced:
                continue
            created = float(row["created_ts"] or 0)
            if cutoff and created < cutoff:
                remove.append(artifact_id)
                bytes_removed += int(row["size"] or 0)
        remaining = [row for row in rows
                     if str(row["artifact_id"]) not in set(remove)
                     and (include_referenced or not int(row["refs"] or 0))]
        if max_count and len(remaining) > max_count:
            for row in remaining[:len(remaining) - max_count]:
                remove.append(str(row["artifact_id"]))
                bytes_removed += int(row["size"] or 0)
        if max_bytes:
            total = sum(int(row["size"] or 0) for row in remaining
                        if str(row["artifact_id"]) not in set(remove))
            for row in remaining:
                if total <= max_bytes:
                    break
                artifact_id = str(row["artifact_id"])
                if artifact_id in remove:
                    continue
                remove.append(artifact_id)
                total -= int(row["size"] or 0)
                bytes_removed += int(row["size"] or 0)
        remove = list(dict.fromkeys(remove))
        if remove and not dry_run:
            with sqlite_connection(self.path) as db:
                db.executemany("DELETE FROM artifacts WHERE artifact_id=?",
                               [(artifact_id,) for artifact_id in remove])
        return {"removed": len(remove), "bytes_removed": bytes_removed,
                "dry_run": bool(dry_run), "ids": remove[:100],
                "include_referenced": bool(include_referenced),
                "remaining": self.stats()}
