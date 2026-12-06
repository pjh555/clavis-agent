"""Semantic conflict resolution across memory stores."""
from __future__ import annotations

import json
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

from .sqlite_store import sqlite_connection


@dataclass(frozen=True)
class ConflictRecord:
    scope: str
    key: str
    winner: str
    loser: str
    reason: str
    ts: float

    def as_dict(self) -> dict[str, Any]:
        return {"scope": self.scope, "key": self.key,
                "winner": self.winner, "loser": self.loser,
                "reason": self.reason, "ts": self.ts}


class ConflictStore:
    def __init__(self, path: str | Path):
        self.path = Path(path).expanduser()
        self._ensure()

    def _ensure(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with sqlite_connection(self.path) as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS memory_conflicts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    scope TEXT NOT NULL,
                    key TEXT NOT NULL,
                    winner TEXT NOT NULL,
                    loser TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    ts REAL NOT NULL
                )
            """)

    def record(self, *, scope: str, key: str, winner: str, loser: str,
               reason: str) -> ConflictRecord:
        record = ConflictRecord(str(scope), str(key), str(winner),
                                str(loser), str(reason), time.time())
        with sqlite_connection(self.path) as db:
            db.execute(
                "INSERT INTO memory_conflicts(scope,key,winner,loser,reason,ts) "
                "VALUES(?,?,?,?,?,?)",
                (record.scope, record.key, record.winner, record.loser,
                 record.reason, record.ts))
        return record

    def recent(self, limit: int = 50) -> list[ConflictRecord]:
        with sqlite_connection(self.path, rows=True) as db:
            rows = db.execute(
                "SELECT * FROM memory_conflicts ORDER BY ts DESC LIMIT ?",
                (max(1, int(limit)),)).fetchall()
        return [ConflictRecord(str(row["scope"]), str(row["key"]),
                               str(row["winner"]), str(row["loser"]),
                               str(row["reason"]), float(row["ts"]))
                for row in rows]


def resolve_candidates(scope: str, key: str,
                       candidates: Iterable[tuple[str, float, float]],
                       store: ConflictStore | None = None
                       ) -> tuple[str, ConflictRecord | None]:
    """Pick the highest score; ties go to the newest value."""
    items = [(str(value), float(score), float(ts))
             for value, score, ts in candidates]
    if not items:
        return "", None
    items.sort(key=lambda item: (item[1], item[2]), reverse=True)
    winner = items[0][0]
    if len(items) > 1 and items[0][1] == items[1][1]:
        record = store.record(scope=scope, key=key, winner=winner,
                              loser=items[1][0],
                              reason="equal score; newest value wins") if store else None
    elif len(items) > 1:
        record = store.record(scope=scope, key=key, winner=winner,
                              loser=items[1][0],
                              reason="higher score wins") if store else None
    else:
        record = None
    return winner, record
