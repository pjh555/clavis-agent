"""Online value model for task plans.

This is intentionally small and inspectable: a logistic regression over
structural plan features plus per-capability success statistics.  It gives the
planner a *learned* prior instead of relying only on hand-written critic
weights, and it is updated after every completed run (including failures).
"""
from __future__ import annotations

import json
import math
import threading
import time
from pathlib import Path
from typing import Any, Iterable, Mapping

from .models import NodeKind, NodeStatus, PlanStatus, TaskPlan
from ..sqlite_store import sqlite_connection


_SCHEMA = """
CREATE TABLE IF NOT EXISTS value_model_state (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS capability_stats (
    capability TEXT PRIMARY KEY,
    success INTEGER NOT NULL DEFAULT 0,
    failure INTEGER NOT NULL DEFAULT 0,
    last_error TEXT NOT NULL DEFAULT '',
    updated_at REAL NOT NULL
);
"""

_FEATURES = (
    "nodes",
    "verified_ratio",
    "high_risk_ratio",
    "parallel_ratio",
    "budget_norm",
    "cap_success",
    "cap_failure",
    "has_verify",
)


class ValueModel:
    def __init__(self, path: str | Path, *, learning_rate: float = 0.08,
                 l2: float = 0.001):
        self.path = Path(path).expanduser()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.learning_rate = float(learning_rate)
        self.l2 = float(l2)
        self._lock = threading.RLock()
        self.weights: dict[str, float] = {name: 0.0 for name in _FEATURES}
        self.bias = 0.0
        self.updates = 0
        self._capabilities: dict[str, dict[str, Any]] = {}
        with sqlite_connection(self.path) as db:
            db.executescript(_SCHEMA)
            db.commit()
        self._load()

    # ------------------------------------------------------------------
    # Persistence
    # ------------------------------------------------------------------
    def _load(self) -> None:
        with sqlite_connection(self.path, rows=True) as db:
            rows = db.execute(
                "SELECT key,value FROM value_model_state").fetchall()
            for row in rows:
                try:
                    payload = json.loads(str(row["value"] or "{}"))
                except (TypeError, ValueError):
                    continue
                if row["key"] == "weights" and isinstance(payload, dict):
                    for name in _FEATURES:
                        self.weights[name] = float(payload.get(name) or 0.0)
                elif row["key"] == "bias":
                    self.bias = float(payload.get("value") or 0.0)
                elif row["key"] == "updates":
                    self.updates = int(payload.get("value") or 0)
            for row in db.execute(
                    "SELECT * FROM capability_stats").fetchall():
                self._capabilities[str(row["capability"])] = {
                    "success": int(row["success"] or 0),
                    "failure": int(row["failure"] or 0),
                    "last_error": str(row["last_error"] or ""),
                    "updated_at": float(row["updated_at"] or 0),
                }

    def _save(self, *, capability: str = "", success: bool = False,
              error: str = "") -> None:
        now = time.time()
        with self._lock, sqlite_connection(self.path) as db:
            db.execute(
                "INSERT INTO value_model_state(key,value) VALUES(?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                ("weights", json.dumps(self.weights, ensure_ascii=False)))
            db.execute(
                "INSERT INTO value_model_state(key,value) VALUES(?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                ("bias", json.dumps({"value": self.bias})))
            db.execute(
                "INSERT INTO value_model_state(key,value) VALUES(?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                ("updates", json.dumps({"value": self.updates})))
            if capability:
                row = self._capabilities.get(capability, {
                    "success": 0, "failure": 0, "last_error": "",
                    "updated_at": now})
                row["success"] = int(row.get("success") or 0) + (1 if success else 0)
                row["failure"] = int(row.get("failure") or 0) + (0 if success else 1)
                if error:
                    row["last_error"] = str(error)[:500]
                row["updated_at"] = now
                self._capabilities[capability] = row
                db.execute(
                    "INSERT INTO capability_stats"
                    "(capability,success,failure,last_error,updated_at) "
                    "VALUES(?,?,?,?,?) ON CONFLICT(capability) DO UPDATE SET "
                    "success=excluded.success,failure=excluded.failure,"
                    "last_error=excluded.last_error,updated_at=excluded.updated_at",
                    (capability, row["success"], row["failure"],
                     row["last_error"], row["updated_at"]))
            db.commit()

    # ------------------------------------------------------------------
    # Inference
    # ------------------------------------------------------------------
    def features(self, plan: TaskPlan) -> dict[str, float]:
        nodes = list(plan.nodes)
        count = max(1, len(nodes))
        verified = sum(1 for node in nodes if node.verify)
        high_risk = sum(
            1 for node in nodes
            if str(node.metadata.get("risk") or "").lower() == "high")
        independent = sum(1 for node in nodes if not node.depends_on)
        budgets = sum(max(1.0, float(node.budget.max_seconds or 1.0))
                      for node in nodes)
        rates = [self.capability_rate(node.capability) for node in nodes
                 if node.capability]
        failures = [self.capability_failure_rate(node.capability) for node in nodes
                    if node.capability]
        return {
            "nodes": min(1.0, len(nodes) / 12.0),
            "verified_ratio": verified / count,
            "high_risk_ratio": high_risk / count,
            "parallel_ratio": independent / count,
            "budget_norm": min(1.0, budgets / (count * 120.0)),
            "cap_success": sum(rates) / len(rates) if rates else 0.5,
            "cap_failure": sum(failures) / len(failures) if failures else 0.0,
            "has_verify": 1.0 if verified else 0.0,
        }

    def predict(self, plan: TaskPlan) -> float:
        try:
            values = self.features(plan)
        except Exception:
            return 0.5
        z = float(self.bias)
        for name in _FEATURES:
            z += float(self.weights.get(name) or 0.0) * float(values.get(name) or 0.0)
        if z >= 0:
            return 1.0 / (1.0 + math.exp(-z))
        exp_z = math.exp(z)
        return exp_z / (1.0 + exp_z)

    def capability_rate(self, capability: str) -> float:
        row = self._capabilities.get(str(capability or ""))
        if not row:
            return 0.5
        success = int(row.get("success") or 0)
        failure = int(row.get("failure") or 0)
        total = success + failure
        return success / total if total else 0.5

    def capability_failure_rate(self, capability: str) -> float:
        row = self._capabilities.get(str(capability or ""))
        if not row:
            return 0.0
        success = int(row.get("success") or 0)
        failure = int(row.get("failure") or 0)
        total = success + failure
        return failure / total if total else 0.0

    def hints(self, *, limit: int = 3) -> list[str]:
        bad = []
        for capability, row in self._capabilities.items():
            total = int(row.get("success") or 0) + int(row.get("failure") or 0)
            if total < 2:
                continue
            rate = int(row.get("success") or 0) / total
            if rate < 0.5:
                bad.append((rate, total, capability,
                            str(row.get("last_error") or "")))
        bad.sort(key=lambda item: (item[0], -item[1], item[2]))
        return [f"{capability}: 成功率 {rate:.0%}（{total} 次）"
                for rate, total, capability, _ in bad[:max(1, int(limit))]]

    # ------------------------------------------------------------------
    # Learning
    # ------------------------------------------------------------------
    def observe(self, plan: TaskPlan, run: Any,
                attribution: Any | None = None) -> dict[str, Any]:
        status = getattr(run, "status", "")
        status_value = status.value if hasattr(status, "value") else str(status)
        label = 1.0 if status_value == PlanStatus.SUCCEEDED.value else 0.0
        values = self.features(plan)
        prediction = self.predict(plan)
        error = label - prediction
        with self._lock:
            self.bias += self.learning_rate * error
            for name in _FEATURES:
                weight = float(self.weights.get(name) or 0.0)
                gradient = error * float(values.get(name) or 0.0)
                self.weights[name] = weight + self.learning_rate * gradient \
                    - self.learning_rate * self.l2 * weight
            self.updates += 1
        for node in plan.nodes:
            if not node.capability:
                continue
            if node.status is NodeStatus.DONE:
                self._save(capability=node.capability, success=True)
            elif node.status in (NodeStatus.FAILED, NodeStatus.SKIPPED,
                                 NodeStatus.UNCERTAIN):
                self._save(capability=node.capability, success=False,
                           error=node.error)
        self._save()
        return {
            "label": label, "prediction": prediction, "error": error,
            "updates": self.updates, "features": values,
            "attribution": getattr(attribution, "as_dict", lambda: {})()
            if attribution is not None else {},
        }

    def snapshot(self) -> dict[str, Any]:
        return {
            "bias": round(self.bias, 6),
            "weights": {name: round(value, 6)
                        for name, value in self.weights.items()},
            "updates": self.updates,
            "capabilities": len(self._capabilities),
        }
