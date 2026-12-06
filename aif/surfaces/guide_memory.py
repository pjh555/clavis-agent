"""Reusable desktop guidance keyed by goal and visible screen text."""
from __future__ import annotations

import hashlib
import json
import re
import time
from pathlib import Path

from ..sqlite_store import sqlite_connection


class GuideMemory:
    def __init__(self, path: str | Path):
        self.path = Path(path).expanduser()
        self._ensure()

    def _ensure(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with sqlite_connection(self.path) as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS guide_steps (
                    goal TEXT NOT NULL,
                    screen_hash TEXT NOT NULL,
                    step TEXT NOT NULL,
                    hits INTEGER NOT NULL DEFAULT 0,
                    last_ts INTEGER NOT NULL,
                    PRIMARY KEY(goal, screen_hash)
                )
            """)

    @staticmethod
    def digest(goal: str, screen_text: str) -> str:
        value = re.sub(r"\s+", " ", str(screen_text or "")).strip()
        return hashlib.sha256(
            (str(goal or "") + "\x00" + value).encode("utf-8")).hexdigest()

    def get(self, goal: str, screen_text: str) -> dict | None:
        key = self.digest(goal, screen_text)
        with sqlite_connection(self.path, rows=True) as db:
            row = db.execute(
                "SELECT step FROM guide_steps WHERE goal=? AND screen_hash=?",
                (str(goal), key)).fetchone()
            if row is None:
                return None
            try:
                step = json.loads(row["step"])
            except (TypeError, ValueError):
                return None
            db.execute(
                "UPDATE guide_steps SET hits=hits+1, last_ts=? "
                "WHERE goal=? AND screen_hash=?",
                (int(time.time()), str(goal), key))
        return step if isinstance(step, dict) else None

    def remember(self, goal: str, screen_text: str, step: dict) -> None:
        key = self.digest(goal, screen_text)
        with sqlite_connection(self.path) as db:
            db.execute(
                "INSERT INTO guide_steps(goal,screen_hash,step,hits,last_ts) "
                "VALUES(?,?,?,1,?) ON CONFLICT(goal,screen_hash) DO UPDATE SET "
                "step=excluded.step, last_ts=excluded.last_ts",
                (str(goal), key, json.dumps(step, ensure_ascii=False),
                 int(time.time())))
