"""Durable interaction turns in the shared AIF SQLite database."""
from __future__ import annotations

import json
import sqlite3
import threading
from pathlib import Path
from typing import Any, Iterable, Mapping

from ..sqlite_store import sqlite_connection

_TABLE = """
CREATE TABLE IF NOT EXISTS interaction_turns (
    turn_id INTEGER PRIMARY KEY,
    kind TEXT NOT NULL DEFAULT '',
    ts REAL NOT NULL DEFAULT 0,
    text TEXT NOT NULL DEFAULT '',
    decision TEXT NOT NULL DEFAULT '{}',
    outcome TEXT NOT NULL DEFAULT '{}',
    triage TEXT NOT NULL DEFAULT '{}',
    latency_ms INTEGER NOT NULL DEFAULT 0,
    dedup_key TEXT NOT NULL DEFAULT '',
    duplicate INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'done'
);
"""

_SPOKEN = "LENGTH(TRIM(COALESCE(json_extract(outcome,'$.message'),'')))>0"
_PUBLIC_INTERACTION = _SPOKEN + " OR json_type(outcome,'$.companion_context')='object'"


def has_public_outcome(outcome: Mapping[str, Any]) -> bool:
    return bool(str(outcome.get("message") or "").strip()
                or isinstance(outcome.get("companion_context"), dict))


class TurnStore:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._closed = False
        self._conn = sqlite3.connect(str(self.path), check_same_thread=False, timeout=15)
        with self._lock:
            self._conn.executescript(_TABLE)
            columns = {str(row[1]) for row in self._conn.execute(
                "PRAGMA table_info(interaction_turns)").fetchall()}
            if "status" not in columns:
                self._conn.execute(
                    "ALTER TABLE interaction_turns "
                    "ADD COLUMN status TEXT NOT NULL DEFAULT 'done'")
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._conn.close()

    def upsert(self, turns: Iterable[Mapping[str, Any]]) -> None:
        with self._lock:
            try:
                for item in turns:
                    if not isinstance(item, Mapping):
                        continue
                    turn_id = int(item.get("id") or item.get("turn_id") or 0)
                    if turn_id <= 0:
                        continue
                    self._conn.execute(
                        "INSERT OR REPLACE INTO interaction_turns"
                        "(turn_id,kind,ts,text,decision,outcome,triage,latency_ms,"
                        "dedup_key,duplicate,status) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                        (turn_id, str(item.get("kind") or ""),
                         float(item.get("ts") or 0), str(item.get("text") or ""),
                         json.dumps(item.get("decision") or {}, ensure_ascii=False),
                         json.dumps(item.get("outcome") or {}, ensure_ascii=False),
                         json.dumps(item.get("triage") or {}, ensure_ascii=False),
                         int(item.get("latency_ms") or 0),
                         str(item.get("dedup_key") or ""),
                         1 if item.get("duplicate") else 0,
                         str(item.get("status") or "done")))
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise

    def recent(self, limit: int = 24) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM interaction_turns ORDER BY turn_id DESC LIMIT ?",
                (max(1, int(limit)),)).fetchall()
        return [self._decode(row) for row in reversed(rows)]

    @staticmethod
    def _decode(row) -> dict:
        return {"id": row[0], "kind": row[1], "ts": row[2], "text": row[3],
                "decision": json.loads(row[4] or "{}"),
                "outcome": json.loads(row[5] or "{}"),
                "triage": json.loads(row[6] or "{}"),
                "latency_ms": row[7], "dedup_key": row[8],
                "duplicate": bool(row[9]), "status": str(row[10] or "done")}

    def read_projection(self, limit: int) -> tuple[list[dict], dict | None, int]:
        """Load committed turns and their event cursor from one read transaction."""
        with sqlite_connection(self.path) as db:
            db.execute("BEGIN")
            cursor, = db.execute(
                "SELECT COALESCE(MAX(seq), "
                "(SELECT seq FROM sqlite_sequence WHERE name='interaction_events'),0) "
                "FROM interaction_events WHERE topic='interaction'").fetchone()
            recent = db.execute(
                "SELECT * FROM interaction_turns ORDER BY turn_id DESC LIMIT ?",
                (max(1, int(limit)),)).fetchall()
            spoken = db.execute(
                "SELECT * FROM interaction_turns WHERE " + _PUBLIC_INTERACTION + " "
                "ORDER BY turn_id DESC LIMIT 1").fetchone()
        return ([self._decode(row) for row in recent],
                self._decode(spoken) if spoken else None, int(cursor))

    def last_spoken(self) -> dict | None:
        """Return the most recent turn with a non-empty spoken message."""
        return self._last_public(include_context=False)

    def last_interaction(self) -> dict | None:
        """Return the latest speech, context card, or silent context change."""
        return self._last_public(include_context=True)

    def _last_public(self, *, include_context: bool) -> dict | None:
        predicate = _PUBLIC_INTERACTION if include_context else _SPOKEN
        with self._lock:
            try:
                row = self._conn.execute(
                    "SELECT * FROM interaction_turns WHERE " + predicate +
                    " ORDER BY turn_id DESC LIMIT 1").fetchone()
            except sqlite3.OperationalError:
                row = None
                for candidate in self._conn.execute(
                        "SELECT * FROM interaction_turns"
                        " ORDER BY turn_id DESC LIMIT 200").fetchall():
                    outcome = json.loads(candidate[5] or "{}")
                    if (has_public_outcome(outcome) if include_context else
                            str(outcome.get("message") or "").strip()):
                        row = candidate
                        break
        if row is None:
            return None
        return self._decode(row)

    def get(self, turn_id: int) -> dict | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM interaction_turns WHERE turn_id=?",
                (int(turn_id),)).fetchone()
        if row is None:
            return None
        return self._decode(row)

    def next_id(self) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT COALESCE(MAX(turn_id), 0) FROM interaction_turns").fetchone()
        return int(row[0] or 0) + 1
