"""LangGraph-style turn checkpoints (durable execution hook).

A turn is no longer an in-memory dict: every phase is checkpointed so a turn
that was interrupted by a restart can be reported as pending and resumed.
"""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

from ..sqlite_store import sqlite_connection


TERMINAL_PHASES = ("done", "failed", "cancelled")
PHASES = ("request", "observe", "triage", "fast:act", "graph:orient", "graph:decide", "graph:act",
          "graph:speak", "graph:reflect", "orient", "decide", "act", "speak",
          "reflect", *TERMINAL_PHASES)


class TurnCheckpointer:
    def __init__(self, path: str | Path):
        self.path = Path(path).expanduser()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        with self._connect() as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS turn_checkpoints (
                    turn_id INTEGER NOT NULL,
                    phase TEXT NOT NULL,
                    state TEXT NOT NULL DEFAULT '{}',
                    ts INTEGER NOT NULL,
                    PRIMARY KEY (turn_id, phase)
                )
            """)
            db.commit()

    def _connect(self):
        return sqlite_connection(self.path, rows=True)

    def save(self, turn_id: int, phase: str,
             state: dict[str, Any] | None = None) -> bool:
        if int(turn_id) <= 0 or phase not in PHASES:
            return False
        with self._lock, self._connect() as db:
            # Serialize the terminal check and insert across independent
            # TurnCheckpointer instances, not only threads sharing this object.
            db.execute("BEGIN IMMEDIATE")
            terminal = db.execute(
                "SELECT phase FROM turn_checkpoints WHERE turn_id=? "
                "AND phase IN ('done','failed','cancelled') LIMIT 1",
                (int(turn_id),)).fetchone()
            # Terminal states are immutable. This prevents a late graph phase or
            # background worker from turning a completed/failed/cancelled turn
            # back into a pending one.
            if terminal is not None:
                return str(terminal["phase"]) == phase
            db.execute(
                "INSERT OR REPLACE INTO turn_checkpoints(turn_id,phase,state,ts) VALUES(?,?,?,?)",
                (int(turn_id), phase,
                 json.dumps(state or {}, ensure_ascii=False, default=str), int(time.time())))
            db.commit()
            return True

    def phase(self, turn_id: int) -> str:
        with self._connect() as db:
            rows = db.execute(
                "SELECT phase FROM turn_checkpoints WHERE turn_id=? "
                "ORDER BY CASE WHEN phase IN ('done','failed','cancelled') "
                "THEN 1 ELSE 0 END DESC, rowid DESC",
                (turn_id,)).fetchall()
        return str(rows[0]["phase"]) if rows else ""

    def next_id(self) -> int:
        """Return an id above every terminal or pending checkpoint."""
        with self._connect() as db:
            row = db.execute(
                "SELECT COALESCE(MAX(turn_id), 0) FROM turn_checkpoints").fetchone()
        return int(row[0] or 0) + 1

    def pending(self, limit: int = 8) -> list[dict]:
        with self._connect() as db:
            rows = db.execute("""
                SELECT c.turn_id, c.phase, c.state, c.ts
                FROM turn_checkpoints c
                JOIN (SELECT turn_id, MAX(rowid) AS rid FROM turn_checkpoints GROUP BY turn_id) m
                  ON c.turn_id=m.turn_id AND c.rowid=m.rid
                WHERE NOT EXISTS (
                    SELECT 1 FROM turn_checkpoints terminal
                    WHERE terminal.turn_id=c.turn_id
                      AND terminal.phase IN ('done','failed','cancelled')
                )
                ORDER BY c.rowid DESC LIMIT ?
            """, (limit,)).fetchall()
        return [{"turn_id": row["turn_id"], "phase": row["phase"],
                 "state": self.last_state(row["turn_id"]), "ts": row["ts"]} for row in rows]

    def last_state(self, turn_id: int) -> dict[str, Any]:
        """Merge all checkpoint states in order to rebuild the interrupted state."""
        with self._connect() as db:
            rows = db.execute(
                "SELECT phase,state FROM turn_checkpoints WHERE turn_id=? ORDER BY rowid ASC",
                (turn_id,)).fetchall()
        merged: dict[str, Any] = {}
        for row in rows:
            try:
                merged.update(json.loads(row["state"] or "{}"))
            except (ValueError, TypeError):
                continue
        return merged

    def complete(self, turn_id: int, state: dict[str, Any] | None = None) -> bool:
        return self.save(turn_id, "done", state)

    def fail(self, turn_id: int, state: dict[str, Any] | None = None) -> bool:
        return self.save(turn_id, "failed", state)

    def cancel(self, turn_id: int, state: dict[str, Any] | None = None) -> bool:
        return self.save(turn_id, "cancelled", state)
