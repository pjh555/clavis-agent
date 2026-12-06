"""Online utility weight updates from user/agent feedback."""
from __future__ import annotations

import time
from pathlib import Path

from ..sqlite_store import sqlite_connection


class UtilityLearner:
    def __init__(self, path: str | Path, *, learning_rate: float = 0.06,
                 exploration: float = 0.35):
        self.path = Path(path).expanduser()
        self.learning_rate = float(learning_rate)
        self.exploration = float(exploration)
        self._ensure()

    def _ensure(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with sqlite_connection(self.path) as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS utility_weights (
                    action TEXT NOT NULL,
                    component TEXT NOT NULL,
                    weight REAL NOT NULL DEFAULT 0,
                    updates INTEGER NOT NULL DEFAULT 0,
                    updated_ts REAL NOT NULL,
                    PRIMARY KEY(action, component)
                )
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS utility_context_weights (
                    context TEXT NOT NULL,
                    action TEXT NOT NULL,
                    component TEXT NOT NULL,
                    weight REAL NOT NULL DEFAULT 0,
                    updates INTEGER NOT NULL DEFAULT 0,
                    updated_ts REAL NOT NULL,
                    PRIMARY KEY(context, action, component)
                )
            """)

    def _weights(self, action: str, context: str = "") -> dict[str, float]:
        with sqlite_connection(self.path, rows=True) as db:
            if context:
                rows = db.execute(
                    "SELECT component,weight FROM utility_context_weights "
                    "WHERE context=? AND action=?", (str(context), str(action))).fetchall()
            else:
                rows = db.execute(
                    "SELECT component,weight FROM utility_weights WHERE action=?",
                    (str(action),)).fetchall()
        return {str(row["component"]): float(row["weight"] or 0)
                for row in rows}

    def ucb(self, action: str, context: str = "") -> float:
        with sqlite_connection(self.path, rows=True) as db:
            row = db.execute(
                "SELECT SUM(updates) AS n FROM utility_context_weights "
                "WHERE context=? AND action=?", (str(context), str(action))).fetchone()
        updates = int(row["n"] or 0) if row is not None else 0
        return self.exploration / ((1 + updates) ** 0.5)

    def adjust(self, action: str, components: dict[str, float],
               context: str = "") -> float:
        weights = self._weights(action)
        if context:
            contextual = self._weights(action, context)
            for key, value in contextual.items():
                weights[key] = weights.get(key, 0.0) + value
        total = weights.get("*", 0.0)
        for key, value in components.items():
            total += weights.get(str(key), 0.0) * float(value)
        return max(-1.0, min(1.0, total))

    def snapshot(self, limit: int = 50) -> list[dict]:
        with sqlite_connection(self.path, rows=True) as db:
            rows = db.execute(
                "SELECT * FROM utility_weights ORDER BY updated_ts DESC LIMIT ?",
                (max(1, int(limit)),)).fetchall()
        return [dict(row) for row in rows]

    def observe(self, action: str, *, accepted: bool,
                components: dict[str, float] | None = None,
                context: str = "") -> dict:
        components = components or {}
        reward = 1.0 if accepted else -1.0
        now = time.time()
        with sqlite_connection(self.path, rows=True) as db:
            keys = ["*", *[str(key) for key in components]]
            for key in keys:
                signal = reward * (1.0 if key == "*" else float(components.get(key, 0)))
                for table in ("utility_weights", "utility_context_weights"):
                    if table == "utility_context_weights" and not context:
                        continue
                    where = ("action=? AND component=?" if table == "utility_weights"
                             else "context=? AND action=? AND component=?")
                    args = ((str(action), key) if table == "utility_weights"
                            else (str(context), str(action), key))
                    current = db.execute(
                        f"SELECT weight,updates FROM {table} WHERE {where}",
                        args).fetchone()
                    weight = float(current["weight"] or 0) if current else 0.0
                    updates = int(current["updates"] or 0) if current else 0
                    weight = max(-1.0, min(1.0,
                                           weight + self.learning_rate * signal))
                    if table == "utility_weights":
                        db.execute(
                            "INSERT INTO utility_weights(action,component,weight,"
                            "updates,updated_ts) VALUES(?,?,?,?,?) "
                            "ON CONFLICT(action,component) DO UPDATE SET "
                            "weight=excluded.weight,updates=excluded.updates,"
                            "updated_ts=excluded.updated_ts",
                            (str(action), key, weight, updates + 1, now))
                    else:
                        db.execute(
                            "INSERT INTO utility_context_weights(context,action,"
                            "component,weight,updates,updated_ts) VALUES(?,?,?,?,?,?) "
                            "ON CONFLICT(context,action,component) DO UPDATE SET "
                            "weight=excluded.weight,updates=excluded.updates,"
                            "updated_ts=excluded.updated_ts",
                            (str(context), str(action), key, weight, updates + 1,
                             now))
        return {"action": action, "accepted": accepted, "context": context,
                "bias": self.adjust(action, {}, context),
                "components": self._weights(action, context)}
