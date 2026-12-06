"""SQLite persistence for typed plans and node checkpoints."""
from __future__ import annotations

import fcntl
import hashlib
import json
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Mapping

from ..sqlite_store import sqlite_connection, transaction
from .. import state_sql
from .models import NodeStatus, PlanStatus, TaskPlan
from .runtime import PlanRun

_SCHEMA = """
CREATE TABLE IF NOT EXISTS plan_runs (
    plan_id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL DEFAULT '',
    goal TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'created',
    plan_json TEXT NOT NULL DEFAULT '{}',
    metrics_json TEXT NOT NULL DEFAULT '{}',
    error TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS plan_nodes (
    plan_id TEXT NOT NULL,
    node_id TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    attempts INTEGER NOT NULL DEFAULT 0,
    result_json TEXT NOT NULL DEFAULT 'null',
    evidence_json TEXT NOT NULL DEFAULT '[]',
    error TEXT NOT NULL DEFAULT '',
    started_at REAL NOT NULL DEFAULT 0,
    finished_at REAL NOT NULL DEFAULT 0,
    PRIMARY KEY (plan_id, node_id)
);
CREATE INDEX IF NOT EXISTS idx_plan_runs_status ON plan_runs(status, updated_at);
"""


class PlanStore:
    def __init__(self, path: str | Path, *, artifacts: Any | None = None):
        self.path = Path(path).expanduser()
        self.artifacts = artifacts
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with sqlite_connection(self.path) as db:
            db.executescript(_SCHEMA)
            db.commit()

    @contextmanager
    def owner(self, plan_id: str):
        """Non-blocking claim shared by daemon processes using this store."""
        database = self.path.resolve()
        directory = database.parent / (database.name + ".plan-locks")
        directory.mkdir(mode=0o700, exist_ok=True)
        key = hashlib.sha256(str(plan_id).encode()).hexdigest()
        with (directory / key).open("a+b") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                yield False
            else:
                yield True

    def save(self, run: PlanRun) -> None:
        now = time.time()
        with transaction(self.path) as db:
            state_sql.save_plan(db, run, now=now)

    def load(self, plan_id: str) -> PlanRun | None:
        with sqlite_connection(self.path, rows=True) as db:
            db.execute("BEGIN")
            row = db.execute("SELECT * FROM plan_runs WHERE plan_id=?",
                             (str(plan_id),)).fetchone()
            if row is None:
                return None
            node_rows = db.execute(
                "SELECT * FROM plan_nodes WHERE plan_id=? ORDER BY rowid",
                (str(plan_id),)).fetchall()
        plan = TaskPlan.from_dict(_json(row["plan_json"], {}))
        saved = {str(item["node_id"]): item for item in node_rows}
        for node in plan.nodes:
            item = saved.get(node.id)
            if not item:
                continue
            try:
                node.status = NodeStatus(str(item["status"]))
            except ValueError:
                node.status = NodeStatus.PENDING
            node.attempts = int(item["attempts"] or 0)
            node.result = _json(item["result_json"], None)
            node.evidence = []
            for evidence in _json(item["evidence_json"], []):
                from .models import Evidence
                if isinstance(evidence, Mapping):
                    node.evidence.append(Evidence.from_dict(evidence))
            node.error = str(item["error"] or "")
            node.started_at = float(item["started_at"] or 0)
            node.finished_at = float(item["finished_at"] or 0)
        try:
            status = PlanStatus(str(row["status"]))
        except ValueError:
            status = PlanStatus.CREATED
        return PlanRun(
            plan=plan, status=status, error=str(row["error"] or ""),
            started_at=float(row["created_at"] or 0),
            finished_at=float(row["updated_at"] or 0),
            metrics=_json(row["metrics_json"], {}),
        )

    def list(self, *, limit: int = 50) -> list[dict[str, Any]]:
        with sqlite_connection(self.path, rows=True) as db:
            rows = db.execute(
                "SELECT plan_id,task_id,goal,status,error,created_at,updated_at "
                "FROM plan_runs ORDER BY updated_at DESC LIMIT ?",
                (max(1, min(200, int(limit))),)).fetchall()
        return [dict(row) for row in rows]

    def delete(self, plan_id: str) -> bool:
        with self.owner(plan_id) as owned:
            if not owned:
                return False
            task_id = ""
            with sqlite_connection(self.path) as db:
                row = db.execute(
                    "SELECT task_id FROM plan_runs WHERE plan_id=?",
                    (str(plan_id),)).fetchone()
                task_id = str(row[0] or "") if row is not None else ""
            with transaction(self.path) as db:
                db.execute("DELETE FROM plan_nodes WHERE plan_id=?", (str(plan_id),))
                cursor = db.execute("DELETE FROM plan_runs WHERE plan_id=?", (str(plan_id),))
                deleted = cursor.rowcount == 1
            if deleted and self.artifacts is not None:
                try:
                    self.artifacts.release_owner("plan", str(plan_id))
                    if task_id:
                        self.artifacts.release_owner("task", task_id)
                except Exception:
                    pass
            return deleted


def _json(raw: Any, default: Any) -> Any:
    try:
        return json.loads(raw) if isinstance(raw, str) else (raw if raw is not None else default)
    except (TypeError, ValueError):
        return default


def _value(value: Any) -> str:
    return value.value if hasattr(value, "value") else str(value)
