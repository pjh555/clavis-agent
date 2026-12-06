"""Persistent multi-step control sessions with explicit state transitions."""
from __future__ import annotations

import json
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .sqlite_store import sqlite_connection


@dataclass
class ControlStep:
    directive: dict[str, Any]
    status: str = "pending"       # pending | done | failed | skipped
    result: dict[str, Any] = field(default_factory=dict)
    error: str = ""
    attempts: int = 0


@dataclass
class ControlSession:
    session_id: str
    goal: str
    app: str
    platform: str
    steps: list[ControlStep]
    index: int = 0
    status: str = "running"       # running | done | failed | rolled_back
    created_ts: float = field(default_factory=time.time)
    baseline: dict[str, Any] = field(default_factory=dict)

    def current(self) -> ControlStep | None:
        return self.steps[self.index] if 0 <= self.index < len(self.steps) else None

    def advance(self, *, ok: bool = True, result: dict | None = None,
                error: str = "") -> ControlStep | None:
        step = self.current()
        if step is None:
            self.status = "done"
            return None
        step.status = "done" if ok else "failed"
        step.result = dict(result or {})
        step.error = str(error or "")
        if not ok:
            self.status = "failed"
            return step
        self.index += 1
        self.status = "done" if self.index >= len(self.steps) else "running"
        return self.current()

    def append_pending(self, directive: dict) -> ControlStep:
        step = ControlStep(dict(directive))
        self.steps.append(step)
        self.index = len(self.steps) - 1
        self.status = "running"
        return step

    def record_done(self, directive: dict, result: dict | None = None) -> None:
        """Append a verified directive for automatic (execute) sessions."""
        self.steps.append(ControlStep(dict(directive), "done", dict(result or {})))
        self.index = len(self.steps)
        self.status = "running"

    def record_failure(self, error: str = "", directive: dict | None = None,
                       *, max_attempts: int = 2) -> ControlStep:
        """Keep the failed step for a later recovery attempt."""
        step = self.current()
        if step is None:
            step = ControlStep(dict(directive or {}))
            self.steps.append(step)
            self.index = len(self.steps) - 1
        step.attempts += 1
        step.error = str(error or "")
        step.status = "failed" if step.attempts >= max(1, max_attempts) else "pending"
        self.status = "failed" if step.status == "failed" else "running"
        return step

    def resume(self) -> bool:
        if self.status not in ("failed", "rolling_back"):
            return False
        self.status = "running"
        self.index = min(self.index, max(0, len(self.steps) - 1))
        return True

    def rollback(self) -> None:
        for step in self.steps:
            if step.status == "done":
                step.status = "skipped"
        self.index = 0
        self.status = "rolled_back"

    def as_dict(self) -> dict:
        return {"session_id": self.session_id, "goal": self.goal,
                "app": self.app, "platform": self.platform,
                "index": self.index, "status": self.status,
                "steps": [{"directive": step.directive, "status": step.status,
                           "result": step.result, "error": step.error,
                           "attempts": step.attempts}
                          for step in self.steps],
                "created_ts": self.created_ts,
                "baseline": dict(self.baseline)}


class ControlSessionStore:
    def __init__(self, path: str | Path):
        self.path = Path(path).expanduser()
        self._ensure()

    def _ensure(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with sqlite_connection(self.path) as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS control_sessions (
                    session_id TEXT PRIMARY KEY,
                    goal TEXT NOT NULL,
                    app TEXT NOT NULL DEFAULT '',
                    platform TEXT NOT NULL DEFAULT '',
                    state TEXT NOT NULL,
                    updated_ts INTEGER NOT NULL
                )
            """)

    def save(self, session: ControlSession) -> None:
        with sqlite_connection(self.path) as db:
            db.execute(
                "INSERT OR REPLACE INTO control_sessions"
                "(session_id,goal,app,platform,state,updated_ts) VALUES(?,?,?,?,?,?)",
                (session.session_id, session.goal, session.app, session.platform,
                 json.dumps(session.as_dict(), ensure_ascii=False),
                 int(time.time())))

    def load(self, session_id: str) -> ControlSession | None:
        with sqlite_connection(self.path, rows=True) as db:
            row = db.execute("SELECT state FROM control_sessions WHERE session_id=?",
                             (str(session_id),)).fetchone()
        if row is None:
            return None
        try:
            data = json.loads(row["state"])
        except (TypeError, ValueError):
            return None
        steps = [ControlStep(item.get("directive") or {},
                             str(item.get("status") or "pending"),
                             dict(item.get("result") or {}),
                             str(item.get("error") or ""),
                             int(item.get("attempts") or 0))
                 for item in data.get("steps") or [] if isinstance(item, dict)]
        return ControlSession(
            session_id=str(data.get("session_id") or session_id),
            goal=str(data.get("goal") or ""), app=str(data.get("app") or ""),
            platform=str(data.get("platform") or ""), steps=steps,
            index=int(data.get("index") or 0), status=str(data.get("status") or "running"),
            created_ts=float(data.get("created_ts") or time.time()),
            baseline=dict(data.get("baseline") or {}))

    def find_latest(self, *, goal: str, platform: str = "", app: str = "",
                    statuses: tuple[str, ...] = ("running", "failed")) -> ControlSession | None:
        clauses = ["goal=?"]
        values: list[Any] = [str(goal)]
        if platform:
            clauses.append("platform=?")
            values.append(str(platform))
        if app:
            clauses.append("app=?")
            values.append(str(app))
        with sqlite_connection(self.path, rows=True) as db:
            rows = db.execute(
                "SELECT session_id FROM control_sessions WHERE " +
                " AND ".join(clauses) +
                " ORDER BY updated_ts DESC LIMIT 12", tuple(values)).fetchall()
        for row in rows:
            session = self.load(str(row["session_id"]))
            if session is not None and session.status in statuses:
                return session
        return None

    def recent(self, limit: int = 20) -> list[ControlSession]:
        with sqlite_connection(self.path, rows=True) as db:
            rows = db.execute(
                "SELECT session_id FROM control_sessions "
                "ORDER BY updated_ts DESC LIMIT ?", (max(1, int(limit)),)).fetchall()
        return [session for row in rows
                if (session := self.load(str(row["session_id"]))) is not None]

    def delete(self, session_id: str) -> None:
        with sqlite_connection(self.path) as db:
            db.execute("DELETE FROM control_sessions WHERE session_id=?",
                       (str(session_id),))


def start_session(goal: str, app: str, platform: str,
                  directives: list[dict]) -> ControlSession:
    return ControlSession("ctrl_" + uuid.uuid4().hex, goal, app, platform,
                          [ControlStep(dict(item)) for item in directives])
