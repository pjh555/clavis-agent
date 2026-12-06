"""Write-ahead log with commit/rollback semantics for interaction state.

Checkpoints record *where* a turn was; a WAL records *what changed* and makes
the change atomic.  On startup, committed transactions that were not yet
applied are rolled forward, and uncommitted ones are rolled back — the durable
execution property a plain checkpoint cannot provide.
"""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Callable

from ..sqlite_store import sqlite_connection


class WriteAheadLog:
    def __init__(self, path: str | Path):
        self.path = Path(path).expanduser()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        with self._connect() as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS wal_tx (
                    tx_id TEXT PRIMARY KEY,
                    status TEXT NOT NULL,
                    created_ts INTEGER NOT NULL,
                    closed_ts INTEGER
                )
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS wal_entry (
                    tx_id TEXT NOT NULL,
                    seq INTEGER NOT NULL,
                    key TEXT NOT NULL,
                    value TEXT NOT NULL,
                    PRIMARY KEY (tx_id, seq)
                )
            """)
            db.commit()

    def _connect(self):
        return sqlite_connection(self.path)

    def begin(self, tx_id: str) -> None:
        with self._lock, self._connect() as db:
            db.execute("INSERT OR REPLACE INTO wal_tx(tx_id,status,created_ts) VALUES(?,?,?)",
                       (tx_id, "pending", int(time.time())))
            db.commit()

    def write(self, tx_id: str, key: str, value: Any) -> None:
        with self._lock, self._connect() as db:
            row = db.execute("SELECT COALESCE(MAX(seq),0) FROM wal_entry WHERE tx_id=?",
                             (tx_id,)).fetchone()
            db.execute("INSERT INTO wal_entry(tx_id,seq,key,value) VALUES(?,?,?,?)",
                       (tx_id, int(row[0] or 0) + 1, key,
                        json.dumps(value, ensure_ascii=False, default=str)))
            db.commit()

    def commit(self, tx_id: str) -> None:
        with self._lock, self._connect() as db:
            db.execute("UPDATE wal_tx SET status='committed',closed_ts=? WHERE tx_id=?",
                       (int(time.time()), tx_id))
            db.commit()

    def abort(self, tx_id: str) -> None:
        with self._lock, self._connect() as db:
            db.execute("DELETE FROM wal_entry WHERE tx_id=?", (tx_id,))
            db.execute("UPDATE wal_tx SET status='aborted',closed_ts=? WHERE tx_id=?",
                       (int(time.time()), tx_id))
            db.commit()

    def entries(self, tx_id: str) -> dict[str, Any]:
        with self._connect() as db:
            rows = db.execute("SELECT key,value FROM wal_entry WHERE tx_id=? ORDER BY seq",
                              (tx_id,)).fetchall()
        return {row[0]: json.loads(row[1]) for row in rows}

    def recover(self, apply: Callable[[dict[str, Any]], None]) -> dict[str, int]:
        """Roll forward committed tx, discard pending ones, then vacuum entries."""
        with self._lock, self._connect() as db:
            tx_rows = db.execute(
                "SELECT tx_id,status FROM wal_tx "
                "ORDER BY COALESCE(closed_ts,created_ts),rowid").fetchall()
            committed = [row[0] for row in tx_rows if row[1] == "committed"]
            pending = [row[0] for row in tx_rows if row[1] == "pending"]
        applied = 0
        for tx_id in committed:
            state = self.entries(tx_id)
            if state:
                apply(state)
                applied += 1
        for tx_id in pending:
            state = self.entries(tx_id)
            before = state.get("loop_state_before")
            if isinstance(before, dict):
                apply({"loop_state": before})
        with self._lock, self._connect() as db:
            for tx_id in pending:
                db.execute("DELETE FROM wal_entry WHERE tx_id=?", (tx_id,))
                db.execute("UPDATE wal_tx SET status='aborted',closed_ts=? WHERE tx_id=?",
                           (int(time.time()), tx_id))
            for tx_id in committed:
                db.execute("DELETE FROM wal_entry WHERE tx_id=?", (tx_id,))
            db.commit()
        return {"rolled_forward": applied, "rolled_back": len(pending)}
