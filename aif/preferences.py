"""Small user preference/habit store for control choices.

This is not a general user model; it records repeated choices (for example,
which control the user picks for a goal) with decayed weights.
"""
from __future__ import annotations

import json
import time
from pathlib import Path

from .sqlite_store import sqlite_connection


class PreferenceStore:
    def __init__(self, path: str | Path, *, half_life_days: float = 30.0):
        self.path = Path(path).expanduser()
        self.half_life = max(1.0, float(half_life_days))
        self._ensure()

    def _ensure(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with sqlite_connection(self.path) as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS user_preferences (
                    scope TEXT NOT NULL,
                    key TEXT NOT NULL,
                    value TEXT NOT NULL,
                    weight REAL NOT NULL DEFAULT 0,
                    updated_ts REAL NOT NULL,
                    PRIMARY KEY(scope, key, value)
                )
            """)

    def observe(self, scope: str, key: str, value: str, *, weight: float = 1.0) -> None:
        with sqlite_connection(self.path) as db:
            db.execute(
                "INSERT INTO user_preferences(scope,key,value,weight,updated_ts) "
                "VALUES(?,?,?,?,?) ON CONFLICT(scope,key,value) DO UPDATE SET "
                "weight=weight+excluded.weight, updated_ts=excluded.updated_ts",
                (str(scope), str(key), str(value), float(weight), time.time()))

    def scores(self, scope: str, key: str,
               candidates: list[str] | None = None) -> dict[str, float]:
        with sqlite_connection(self.path, rows=True) as db:
            rows = db.execute(
                "SELECT value,weight,updated_ts FROM user_preferences "
                "WHERE scope=? AND key=?", (str(scope), str(key))).fetchall()
        now = time.time()
        wanted = set(candidates or ())
        values = {}
        for row in rows:
            value = str(row["value"])
            if wanted and value not in wanted:
                continue
            age_days = max(0.0, (now - float(row["updated_ts"])) / 86400)
            decay = 0.5 ** (age_days / self.half_life)
            values[value] = float(row["weight"]) * decay
        return values

    def preferred(self, scope: str, key: str,
                  candidates: list[str]) -> str:
        if not candidates:
            return ""
        scores = self.scores(scope, key, candidates)
        return max(candidates, key=lambda item: scores.get(item, 0.0))

    def expire(self, ttl_days: float) -> int:
        if ttl_days <= 0:
            return 0
        cutoff = time.time() - float(ttl_days) * 86400
        with sqlite_connection(self.path) as db:
            cursor = db.execute(
                "DELETE FROM user_preferences WHERE updated_ts < ?", (cutoff,))
            return max(0, cursor.rowcount)

    def snapshot(self, scope: str = "") -> dict:
        with sqlite_connection(self.path, rows=True) as db:
            if scope:
                rows = db.execute(
                    "SELECT scope,key,value,weight FROM user_preferences "
                    "WHERE scope=? ORDER BY weight DESC", (scope,)).fetchall()
            else:
                rows = db.execute(
                    "SELECT scope,key,value,weight FROM user_preferences "
                    "ORDER BY weight DESC").fetchall()
        return {"ok": True, "preferences": [dict(row) for row in rows]}
