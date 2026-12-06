"""Induced control skills from completed multi-step sessions.

A skill is a parameterized, re-groundable sequence of verified directives.  It
is not a recorded screen coordinate macro: every tap target is resolved again
against the current screen before reuse.
"""
from __future__ import annotations

import hashlib
import json
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping

from .control import ControlDirective, ControlPlan
from .sqlite_store import sqlite_connection

_TOKEN = re.compile(r"[a-z0-9]+|[\u4e00-\u9fff]")


@dataclass(frozen=True)
class Skill:
    skill_id: str
    name: str
    app: str
    signature: str
    steps: tuple[dict[str, Any], ...]
    successes: int = 1
    failures: int = 0
    last_ts: float = field(default_factory=time.time)

    def as_dict(self) -> dict[str, Any]:
        return {"skill_id": self.skill_id, "name": self.name, "app": self.app,
                "signature": self.signature, "steps": list(self.steps),
                "successes": self.successes, "failures": self.failures,
                "last_ts": self.last_ts}

    def plan(self, goal: str = "") -> ControlPlan | None:
        directives = []
        for item in self.steps:
            if not isinstance(item, Mapping):
                continue
            coords = item.get("coordinates")
            directives.append(ControlDirective(
                str(item.get("id") or "step"),
                str(item.get("instruction") or ""),
                str(item.get("action") or "tap"),
                str(item.get("target") or ""),
                dict(item.get("arguments") or {}),
                dict(item.get("expected") or {}),
                float(item.get("confidence") or 0.6),
                tuple(coords) if isinstance(coords, list) and len(coords) == 2
                else None))
        if not directives:
            return None
        return ControlPlan(goal or self.name, self.app, "execute",
                           tuple(directives), "技能复用：" + self.name)


class SkillStore:
    def __init__(self, path: str | Path):
        self.path = Path(path).expanduser()
        self._ensure()

    def _ensure(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with sqlite_connection(self.path) as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS control_skills (
                    skill_id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    app TEXT NOT NULL DEFAULT '',
                    signature TEXT NOT NULL,
                    steps TEXT NOT NULL,
                    successes INTEGER NOT NULL DEFAULT 1,
                    failures INTEGER NOT NULL DEFAULT 0,
                    last_ts INTEGER NOT NULL,
                    UNIQUE(app, signature)
                )
            """)

    @staticmethod
    def _tokens(value: str) -> set[str]:
        return set(_TOKEN.findall(str(value or "").casefold()))

    @staticmethod
    def _signature(app: str, steps: list[dict]) -> str:
        parts = [str(app)]
        for step in steps:
            parts.append(str(step.get("id") or ""))
            parts.append(str(step.get("target") or ""))
        return "|".join(parts)

    def learn(self, session: Any) -> Skill | None:
        if str(getattr(session, "status", "")) != "done":
            return None
        done = [step.directive for step in getattr(session, "steps", [])
                if getattr(step, "status", "") == "done" and step.directive]
        if len(done) < 2:
            return None
        app = str(getattr(session, "app", ""))
        goal = str(getattr(session, "goal", "") or "控制技能")
        signature = self._signature(app, done)
        now = int(time.time())
        with sqlite_connection(self.path) as db:
            row = db.execute(
                "SELECT skill_id,successes FROM control_skills "
                "WHERE app=? AND signature=?", (app, signature)).fetchone()
            if row is None:
                skill_id = "skill_" + hashlib.sha1(
                    signature.encode("utf-8")).hexdigest()[:16]
                db.execute(
                    "INSERT INTO control_skills(skill_id,name,app,signature,steps,"
                    "successes,failures,last_ts) VALUES(?,?,?,?,?,1,0,?)",
                    (skill_id, goal, app, signature,
                     json.dumps(done, ensure_ascii=False), now))
            else:
                skill_id = str(row[0])
                db.execute(
                    "UPDATE control_skills SET successes=successes+1,last_ts=? "
                    "WHERE skill_id=?", (now, skill_id))
        return self.get(skill_id)

    def get(self, skill_id: str) -> Skill | None:
        with sqlite_connection(self.path, rows=True) as db:
            row = db.execute("SELECT * FROM control_skills WHERE skill_id=?",
                             (str(skill_id),)).fetchone()
        return self._skill(row) if row is not None else None

    def recall(self, goal: str, app: str = "", *, min_score: float = 0.45) -> Skill | None:
        wanted = self._tokens(goal)
        if not wanted:
            return None
        with sqlite_connection(self.path, rows=True) as db:
            if app:
                rows = db.execute(
                    "SELECT * FROM control_skills WHERE app=? "
                    "ORDER BY successes DESC,last_ts DESC LIMIT 40",
                    (str(app),)).fetchall()
            else:
                rows = db.execute(
                    "SELECT * FROM control_skills "
                    "ORDER BY successes DESC,last_ts DESC LIMIT 40").fetchall()
        best = None
        for row in rows:
            score = len(wanted & self._tokens(str(row["name"]))) / max(1, len(wanted))
            if score >= min_score and (best is None or score > best[0]):
                best = (score, self._skill(row))
        return best[1] if best else None

    def expire(self, ttl_days: float) -> int:
        if ttl_days <= 0:
            return 0
        cutoff = time.time() - float(ttl_days) * 86400
        with sqlite_connection(self.path) as db:
            cursor = db.execute("DELETE FROM control_skills WHERE last_ts < ?",
                                (int(cutoff),))
            return max(0, cursor.rowcount)

    def list(self, limit: int = 20) -> list[Skill]:
        with sqlite_connection(self.path, rows=True) as db:
            rows = db.execute(
                "SELECT * FROM control_skills ORDER BY successes DESC,last_ts DESC "
                "LIMIT ?", (max(1, int(limit)),)).fetchall()
        return [self._skill(row) for row in rows]

    @staticmethod
    def _skill(row) -> Skill:
        return Skill(
            skill_id=str(row["skill_id"]), name=str(row["name"]),
            app=str(row["app"]), signature=str(row["signature"]),
            steps=tuple(json.loads(str(row["steps"] or "[]"))),
            successes=int(row["successes"] or 0),
            failures=int(row["failures"] or 0),
            last_ts=float(row["last_ts"] or 0))
