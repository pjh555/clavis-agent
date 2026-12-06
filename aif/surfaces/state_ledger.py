"""Durable verified-state ledger (LongHorizon-Harness style).

A task is not "done" because a tool returned ok; it is done when the real
environment confirmed the effect.  This ledger keeps the two apart:

* ``checkpoint`` stores an accepted step result together with the observation
  that verified it (durable verified state);
* ``fail`` stores failure evidence that the next round can read;
* ``snapshot`` returns the verified state only, which is what a final reply or
  a follow-up round is allowed to rely on.
"""
from __future__ import annotations

import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

from ..sqlite_store import sqlite_connection


class VerifiedStateLedger:
    def __init__(self, path: str | Path):
        self.path = Path(path).expanduser()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        with self._connect() as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS verified_state (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    task_id TEXT NOT NULL,
                    key TEXT NOT NULL,
                    status TEXT NOT NULL,
                    value TEXT NOT NULL DEFAULT '',
                    evidence TEXT NOT NULL DEFAULT '',
                    created_ts INTEGER NOT NULL
                )
            """)
            db.execute("CREATE INDEX IF NOT EXISTS idx_verified_task ON verified_state(task_id)")
            db.commit()

    def _connect(self):
        return sqlite_connection(self.path, rows=True)

    @staticmethod
    def _dump(value: Any) -> str:
        import json
        try:
            return json.dumps(value, ensure_ascii=False, sort_keys=True)
        except (TypeError, ValueError):
            return str(value)

    @staticmethod
    def _load(value: str) -> Any:
        import json
        try:
            return json.loads(value)
        except (TypeError, ValueError):
            return value

    def checkpoint(self, task_id: str, key: str, value: Any, *, evidence: Any = "") -> None:
        with self._lock, self._connect() as db:
            db.execute(
                "INSERT INTO verified_state(task_id,key,status,value,evidence,created_ts) "
                "VALUES(?,?,?,?,?,?)",
                (str(task_id), str(key), "verified", self._dump(value),
                 self._dump(evidence), int(time.time())))
            db.commit()

    def fail(self, task_id: str, key: str, evidence: Any) -> None:
        with self._lock, self._connect() as db:
            db.execute(
                "INSERT INTO verified_state(task_id,key,status,value,evidence,created_ts) "
                "VALUES(?,?,?,?,?,?)",
                (str(task_id), str(key), "failed", "", self._dump(evidence),
                 int(time.time())))
            db.commit()

    def snapshot(self, task_id: str, *, limit: int = 100) -> dict:
        with self._connect() as db:
            rows = db.execute(
                "SELECT * FROM verified_state WHERE task_id=? "
                "ORDER BY id DESC LIMIT ?", (str(task_id), max(1, int(limit)))).fetchall()
        verified: dict[str, Any] = {}
        failures: list[dict] = []
        for row in rows:
            if row["status"] == "verified" and row["key"] not in verified:
                verified[row["key"]] = self._load(row["value"])
            elif row["status"] == "failed":
                failures.append({"key": row["key"], "evidence": self._load(row["evidence"]),
                                 "ts": row["created_ts"]})
        return {"ok": True, "task_id": str(task_id), "verified": verified,
                "failures": failures}

    def clear(self, task_id: str) -> None:
        with self._lock, self._connect() as db:
            db.execute("DELETE FROM verified_state WHERE task_id=?", (str(task_id),))
            db.commit()
