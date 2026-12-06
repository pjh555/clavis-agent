"""Append-only execution-run snapshots for replay and audit.

PlanStore is the mutable current-state projection.  This log keeps the run
payload at completion time so a later refactor can replay or fork it without
depending on a mutable row.
"""
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

from .sqlite_store import sqlite_connection


class ExecutionState:
    def __init__(self, path: str | Path):
        self.path = Path(path).expanduser()
        self._ensure()

    def _ensure(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with sqlite_connection(self.path) as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS execution_runs (
                    run_id TEXT PRIMARY KEY,
                    task_id TEXT NOT NULL DEFAULT '',
                    plan_id TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT '',
                    plan_json TEXT NOT NULL DEFAULT '{}',
                    metrics_json TEXT NOT NULL DEFAULT '{}',
                    error TEXT NOT NULL DEFAULT '',
                    started_at REAL NOT NULL DEFAULT 0,
                    finished_at REAL NOT NULL DEFAULT 0,
                    created_ts REAL NOT NULL
                )
            """)
            db.execute("""
                CREATE INDEX IF NOT EXISTS execution_runs_task
                ON execution_runs(task_id, created_ts)
            """)

    def record(self, run: Any) -> str:
        plan = getattr(run, "plan", None)
        plan_id = str(getattr(plan, "plan_id", "") or "")
        task_id = str(getattr(plan, "task_id", "") or "")
        status = getattr(run, "status", "")
        status = status.value if hasattr(status, "value") else str(status)
        run_id = f"run_{int(time.time() * 1000)}_{plan_id[-12:]}" if plan_id else (
            f"run_{int(time.time() * 1000)}")
        with sqlite_connection(self.path) as db:
            db.execute(
                "INSERT OR REPLACE INTO execution_runs(run_id,task_id,plan_id,"
                "status,plan_json,metrics_json,error,started_at,finished_at,"
                "created_ts) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (run_id, task_id, plan_id, status,
                 json.dumps(plan.as_dict() if plan is not None else {},
                            ensure_ascii=False, default=str),
                 json.dumps(getattr(run, "metrics", {}) or {},
                            ensure_ascii=False, default=str),
                 str(getattr(run, "error", "") or ""),
                 float(getattr(run, "started_at", 0) or 0),
                 float(getattr(run, "finished_at", 0) or 0), time.time()))
        return run_id

    def replay(self, run_id: str) -> dict[str, Any] | None:
        run = self.get(run_id)
        if run is None:
            return None
        from .planning.models import TaskPlan
        from .taint import SIDE_EFFECTS
        try:
            plan = TaskPlan.from_dict(json.loads(run.get("plan_json") or "{}"))
        except (TypeError, ValueError):
            return None
        capabilities = [node.capability for node in plan.nodes if node.capability]
        side_effects = [item for item in capabilities if item in SIDE_EFFECTS]
        return {
            "run": run,
            "plan": plan.as_dict(),
            "replayable": bool(plan.nodes) and not side_effects,
            "side_effects": list(dict.fromkeys(side_effects)),
            "requires_approval": bool(side_effects),
            "nodes": len(plan.nodes),
        }

    def fork_plan(self, run_id: str, *, task_id: str = ""):
        run = self.get(run_id)
        if run is None:
            return None
        from .planning.models import NodeStatus, TaskPlan
        try:
            plan = TaskPlan.from_dict(json.loads(run.get("plan_json") or "{}"))
        except (TypeError, ValueError):
            return None
        if not plan.nodes:
            return None
        fork = plan.fresh_copy(task_id=task_id or plan.task_id)
        fork.metadata["forked_from"] = str(run_id)
        fork.metadata["forked_from_plan"] = str(run.get("plan_id") or "")
        fork.metadata["forked_at"] = time.time()
        for node in fork.nodes:
            node.status = NodeStatus.PENDING
            node.started_at = 0.0
            node.finished_at = 0.0
        return fork

    def get(self, run_id: str) -> dict[str, Any] | None:
        with sqlite_connection(self.path, rows=True) as db:
            row = db.execute("SELECT * FROM execution_runs WHERE run_id=?",
                             (str(run_id),)).fetchone()
        return dict(row) if row is not None else None

    def prune(self, *, max_age_days: float = 30,
              max_count: int = 5000) -> dict[str, int]:
        deleted = 0
        cutoff = time.time() - max(0.0, float(max_age_days)) * 86400
        with sqlite_connection(self.path) as db:
            if max_age_days > 0:
                cursor = db.execute(
                    "DELETE FROM execution_runs WHERE created_ts < ?",
                    (cutoff,))
                deleted += int(cursor.rowcount or 0)
            if max_count > 0:
                cursor = db.execute(
                    "DELETE FROM execution_runs WHERE run_id IN ("
                    "SELECT run_id FROM execution_runs ORDER BY created_ts DESC "
                    "LIMIT -1 OFFSET ?)", (int(max_count),))
                deleted += int(cursor.rowcount or 0)
        return {"deleted": deleted}

    def summary(self, *, limit: int = 500) -> dict[str, Any]:
        with sqlite_connection(self.path, rows=True) as db:
            rows = db.execute(
                "SELECT status,error,started_at,finished_at,metrics_json "
                "FROM execution_runs ORDER BY created_ts DESC LIMIT ?",
                (max(1, min(5000, int(limit))),)).fetchall()
        by_status: dict[str, int] = {}
        durations: list[float] = []
        usage = {"prompt_tokens": 0, "completion_tokens": 0,
                 "total_tokens": 0, "cached_tokens": 0}
        cost_usd = 0.0
        for row in rows:
            status = str(row["status"] or "unknown")
            by_status[status] = by_status.get(status, 0) + 1
            started = float(row["started_at"] or 0)
            finished = float(row["finished_at"] or 0)
            if finished > started > 0:
                durations.append((finished - started) * 1000)
            try:
                metrics = json.loads(row["metrics_json"] or "{}")
            except (TypeError, ValueError):
                metrics = {}
            if isinstance(metrics, dict):
                try:
                    cost_usd += float(metrics.get("cost_usd") or 0.0)
                except (TypeError, ValueError):
                    pass
            values = metrics.get("usage") if isinstance(metrics, dict) else {}
            if not isinstance(values, dict):
                continue
            for key in usage:
                if key == "cached_tokens":
                    details = values.get("prompt_tokens_details")
                    if isinstance(details, dict):
                        usage[key] += int(details.get("cached_tokens") or 0)
                else:
                    usage[key] += int(values.get(key) or 0)
        durations.sort()
        total = len(rows)
        succeeded = by_status.get("succeeded", 0)
        return {
            "window": total,
            "total": total,
            "succeeded": succeeded,
            "success_rate": (succeeded / total) if total else 0.0,
            "by_status": by_status,
            "latency_ms": {
                "avg": (sum(durations) / len(durations)) if durations else 0.0,
                "p95": (durations[min(len(durations) - 1,
                                      int(len(durations) * 0.95))]
                        if durations else 0.0),
                "max": durations[-1] if durations else 0.0,
            },
            "usage": usage,
            "cost_usd": round(cost_usd, 6),
        }

    def recent(self, *, task_id: str = "", limit: int = 50) -> list[dict[str, Any]]:
        with sqlite_connection(self.path, rows=True) as db:
            if task_id:
                rows = db.execute(
                    "SELECT run_id,task_id,plan_id,status,error,started_at,"
                    "finished_at,created_ts FROM execution_runs WHERE task_id=? "
                    "ORDER BY created_ts DESC LIMIT ?",
                    (str(task_id), max(1, int(limit)))).fetchall()
            else:
                rows = db.execute(
                    "SELECT run_id,task_id,plan_id,status,error,started_at,"
                    "finished_at,created_ts FROM execution_runs "
                    "ORDER BY created_ts DESC LIMIT ?",
                    (max(1, int(limit)),)).fetchall()
        return [dict(row) for row in rows]
