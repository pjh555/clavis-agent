"""Durable event bus with consumer cursors (A2A-style streaming substrate).

The previous SSE stream used an in-memory queue: a disconnect lost events and
there was no replay.  This bus persists every interaction event with a mono-
tonic sequence and lets each consumer (QML, logs, future agents) read from its
own cursor — the same shape as A2A's task status/artifact update stream.
"""
from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Any

from ..sqlite_store import sqlite_connection


class DurableEventBus:
    def __init__(self, path: str | Path):
        self.path = Path(path).expanduser()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        with self._connect() as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS interaction_events (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    topic TEXT NOT NULL DEFAULT 'interaction',
                    kind TEXT NOT NULL,
                    payload TEXT NOT NULL,
                    ts INTEGER NOT NULL
                )
            """)
            db.execute("CREATE INDEX IF NOT EXISTS idx_bus_topic ON interaction_events(topic, seq)")
            db.commit()

    def _connect(self):
        return sqlite_connection(self.path)

    def publish(self, kind: str, payload: dict[str, Any], *, topic: str = "interaction") -> int:
        with self._lock, self._connect() as db:
            cursor = db.execute(
                "INSERT INTO interaction_events(topic,kind,payload,ts) VALUES(?,?,?,?)",
                (topic, str(kind), json.dumps(payload, ensure_ascii=False, default=str),
                 int(time.time())))
            db.commit()
            return int(cursor.lastrowid or 0)

    def read_after(self, cursor: int, *, topic: str = "interaction",
                   limit: int = 64) -> tuple[list[dict[str, Any]], int]:
        with self._connect() as db:
            return self._read_after(db, cursor, topic, limit)

    @staticmethod
    def _read_after(db, cursor: int, topic: str, limit: int) -> tuple[list[dict[str, Any]], int]:
        rows = db.execute(
            "SELECT seq,kind,payload,ts FROM interaction_events "
            "WHERE topic=? AND seq>? ORDER BY seq ASC LIMIT ?",
            (topic, int(cursor), max(1, limit))).fetchall()
        events = [{"seq": row[0], "kind": row[1],
                   "payload": json.loads(row[2] or "{}"), "ts": row[3]} for row in rows]
        return events, (events[-1]["seq"] if events else int(cursor))

    def replay_page(self, cursor: int, *, limit: int = 64) -> tuple[list[dict], int, bool]:
        """Read events and detect a pruned cursor from the same SQLite snapshot."""
        with self._connect() as db:
            db.execute("BEGIN")
            oldest, newest = db.execute(
                "SELECT MIN(seq),MAX(seq) FROM interaction_events WHERE topic='interaction'"
            ).fetchone()
            if newest is None:
                head = db.execute(
                    "SELECT seq FROM sqlite_sequence WHERE name='interaction_events'"
                ).fetchone()
                newest = int(head[0]) if head else 0
            floor = int(oldest) - 1 if oldest is not None else newest
            if not floor <= cursor <= newest:
                return [], newest, True
            events, cursor = self._read_after(db, cursor, "interaction", limit)
            return events, cursor, False

    def cursor(self, *, topic: str = "interaction") -> int:
        with self._connect() as db:
            row = db.execute("SELECT MAX(seq) FROM interaction_events WHERE topic=?",
                             (topic,)).fetchone()
        return int(row[0] or 0)

    def trim(self, *, keep: int = 5000) -> None:
        with self._lock, self._connect() as db:
            db.execute(
                "DELETE FROM interaction_events WHERE seq <= "
                "(SELECT MAX(seq)-? FROM interaction_events)", (keep,))
            db.commit()
