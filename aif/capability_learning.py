"""Online capability statistics used to refine planner semantics."""
from __future__ import annotations

import json
import time
from dataclasses import replace
from pathlib import Path
from typing import Any

from .capability_causal import CausalLearner, infer_effects, infer_preconditions
from .capability_semantics import CapabilitySemantics
from .capability_scm import StructuralCausalModel
from .capability_scm_continuous import ContinuousSCM
from .capability_scm_kernel import KernelSCM
from .capability_scm_latent import LatentSCM
from .causal_discovery import CausalDiscovery
from .planning.models import NodeStatus
from .sqlite_store import sqlite_connection


class CapabilityLearner:
    def __init__(self, path: str | Path, *,
                 online_causal: bool = True):
        self.path = Path(path).expanduser()
        self.online_causal = bool(online_causal)
        self.causal = CausalLearner(self.path)
        self.scm = StructuralCausalModel(self.path)
        self.continuous = ContinuousSCM(self.path)
        self.latent = LatentSCM(self.path)
        self.kernel = KernelSCM(self.path)
        self.discovery = CausalDiscovery(self.path)
        self._ensure()

    def _ensure(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with sqlite_connection(self.path) as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS capability_learning (
                    name TEXT PRIMARY KEY,
                    successes INTEGER NOT NULL DEFAULT 0,
                    failures INTEGER NOT NULL DEFAULT 0,
                    total_ms INTEGER NOT NULL DEFAULT 0,
                    samples INTEGER NOT NULL DEFAULT 0,
                    last_error TEXT NOT NULL DEFAULT '',
                    preconditions TEXT NOT NULL DEFAULT '{}',
                    effects TEXT NOT NULL DEFAULT '{}',
                    updated_ts REAL NOT NULL
                )
            """)
            columns = {row[1] for row in db.execute(
                "PRAGMA table_info(capability_learning)").fetchall()}
            if "preconditions" not in columns:
                db.execute("ALTER TABLE capability_learning ADD COLUMN "
                           "preconditions TEXT NOT NULL DEFAULT '{}'")
            if "effects" not in columns:
                db.execute("ALTER TABLE capability_learning ADD COLUMN "
                           "effects TEXT NOT NULL DEFAULT '{}'")

    def observe_plan(self, plan, run) -> None:
        # Causal models write via their own SQLite connections. Finish those
        # writes before taking the plan-wide statistics transaction.
        observations = []
        for node in getattr(plan, "nodes", ()):
            name = str(getattr(node, "capability", "") or "")
            if not name:
                continue
            ok = getattr(node, "status", None) in (
                NodeStatus.DONE, NodeStatus.DONE.value)
            elapsed = max(0, int((float(getattr(node, "finished_at", 0) or 0)
                                  - float(getattr(node, "started_at", 0) or 0))
                                 * 1000))
            inferred_pre = infer_preconditions(node, ok)
            inferred_effects = infer_effects(node, ok)
            if self.online_causal:
                before, after = _numeric_transition(node, ok)
                self.causal.observe_node(node, ok)
                self.scm.observe(name, set(), set(inferred_effects), ok=ok,
                                 missing=inferred_pre)
                self.continuous.observe(name, before, after, ok=ok)
                self.latent.observe(name, before, after,
                                    action=1.0 if ok else 0.0)
                self.kernel.observe(name, before, after)
                self.discovery.observe_transition(name, before, after)
            observations.append((name, ok, elapsed, str(getattr(node, "error", "") or "")[:400],
                                 inferred_pre, inferred_effects))

        with sqlite_connection(self.path) as db:
            for name, ok, elapsed, error, inferred_pre, inferred_effects in observations:
                row = db.execute(
                    "SELECT preconditions,effects FROM capability_learning "
                    "WHERE name=?", (name,)).fetchone()
                preconditions = _counts(row[0] if row else "{}")
                effects = _counts(row[1] if row else "{}")
                for item in inferred_pre:
                    preconditions[item] = preconditions.get(item, 0) + 1
                for item in inferred_effects:
                    effects[item] = effects.get(item, 0) + 1
                db.execute(
                    "INSERT INTO capability_learning(name,successes,failures,"
                    "total_ms,samples,last_error,preconditions,effects,updated_ts) "
                    "VALUES(?,?,?,?,?,?,?,?,?) "
                    "ON CONFLICT(name) DO UPDATE SET "
                    "successes=successes+excluded.successes,"
                    "failures=failures+excluded.failures,"
                    "total_ms=total_ms+excluded.total_ms,"
                    "samples=samples+excluded.samples,"
                    "last_error=CASE WHEN excluded.last_error!='' "
                    "THEN excluded.last_error ELSE last_error END,"
                    "preconditions=excluded.preconditions,"
                    "effects=excluded.effects,"
                    "updated_ts=excluded.updated_ts",
                    (name, int(ok), int(not ok), elapsed, 1, error,
                     json.dumps(preconditions, ensure_ascii=False),
                     json.dumps(effects, ensure_ascii=False),
                     time.time()))

    def stats(self, name: str) -> dict:
        with sqlite_connection(self.path, rows=True) as db:
            row = db.execute("SELECT * FROM capability_learning WHERE name=?",
                             (str(name),)).fetchone()
        if row is None:
            return {"successes": 0, "failures": 0, "samples": 0,
                    "success_rate": 0.5, "avg_latency_ms": 0, "last_error": ""}
        total = int(row["successes"] or 0) + int(row["failures"] or 0)
        return {"successes": int(row["successes"] or 0),
                "failures": int(row["failures"] or 0),
                "samples": int(row["samples"] or 0),
                "success_rate": (int(row["successes"] or 0) / total
                                 if total else 0.5),
                "avg_latency_ms": int(row["total_ms"] or 0) // max(1, total),
                "last_error": str(row["last_error"] or "")}

    def snapshot(self, limit: int = 50) -> list[dict]:
        with sqlite_connection(self.path, rows=True) as db:
            rows = db.execute(
                "SELECT * FROM capability_learning ORDER BY updated_ts DESC LIMIT ?",
                (max(1, int(limit)),)).fetchall()
        return [{"name": row["name"], "successes": row["successes"],
                 "failures": row["failures"], "samples": row["samples"],
                 "avg_latency_ms": (int(row["total_ms"] or 0) //
                                    max(1, int(row["successes"] or 0) +
                                        int(row["failures"] or 0))),
                 "last_error": row["last_error"]} for row in rows]

    def scm_summary(self, name: str) -> dict:
        """Return every causal layer for one capability.

        The discrete and continuous layers answer *what changed*; the latent
        and kernel layers expose unobserved factors and nonlinear response
        curves.  Fits are created lazily so querying a new capability does not
        require an explicit training endpoint.
        """
        latent_fit = None
        try:
            latent_fit = self.latent.get(name) or self.latent.fit(name)
        except Exception:
            latent_fit = None
        kernel_fit = None
        try:
            kernel_fit = self.kernel.get(name) or self.kernel.fit(name)
        except Exception:
            kernel_fit = None
        counterfactual = None
        if kernel_fit is not None and kernel_fit.x_train:
            state = dict(zip(kernel_fit.features, kernel_fit.x_train[-1]))
            try:
                counterfactual = self.kernel.counterfactual(name, state)
            except Exception:
                counterfactual = None
        try:
            continuous = self.continuous.predict(name).as_dict()
        except Exception:
            continuous = {"capability": name, "effects": {},
                          "preconditions": {}, "latent_residual": 0.0}
        return {
            "name": name,
            "stats": self.stats(name),
            "discrete": self.scm.intervene(name).as_dict(),
            "continuous": continuous,
            "latent": latent_fit.as_dict() if latent_fit is not None else None,
            "kernel": kernel_fit.as_dict() if kernel_fit is not None else None,
            "kernel_samples": (len(kernel_fit.x_train)
                               if kernel_fit is not None else 0),
            "counterfactual": counterfactual,
        }

    def apply(self, entry: CapabilitySemantics) -> CapabilitySemantics:
        stats = self.stats(entry.name)
        if not stats["samples"]:
            return entry
        cost = min(1.0, 0.1 + stats["avg_latency_ms"] / 60000.0)
        risk = entry.risk
        if stats["success_rate"] < 0.45:
            risk = "high"
        preconditions = list(entry.preconditions)
        effects = list(entry.effects)
        with sqlite_connection(self.path, rows=True) as db:
            row = db.execute(
                "SELECT preconditions,effects FROM capability_learning "
                "WHERE name=?", (entry.name,)).fetchone()
        if row is not None:
            for name, count in _counts(row["preconditions"]).items():
                if count >= 1 and name not in preconditions:
                    preconditions.append(name)
            for name, count in _counts(row["effects"]).items():
                if count >= 1 and name not in effects:
                    effects.append(name)
        merged = replace(entry, cost=round(cost, 3), risk=risk,
                         success_rate=stats["success_rate"],
                         observations=stats["samples"],
                         avg_latency_ms=stats["avg_latency_ms"],
                         preconditions=tuple(preconditions),
                         effects=tuple(effects))
        learned = self.causal.merge(merged)
        intervention = self.scm.intervene(entry.name)
        effects = list(learned.effects)
        for effect in intervention.effects:
            if effect not in effects:
                effects.append(effect)
        return replace(learned, effects=tuple(effects))


def _counts(raw: Any) -> dict[str, int]:
    try:
        value = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return {}
    return {str(key): int(val or 0) for key, val in value.items()} \
        if isinstance(value, dict) else {}


def _numeric_transition(node: Any, ok: bool) -> tuple[dict[str, float],
                                                      dict[str, float]]:
    """Build the continuous state pair consumed by the SCM layers."""
    started = float(getattr(node, "started_at", 0) or 0)
    finished = float(getattr(node, "finished_at", 0) or 0)
    elapsed = (max(0.0, finished - started)
               if started > 0 and finished >= started else 0.0)
    result = getattr(node, "result", None)
    try:
        output_size = len(json.dumps(result, default=str, ensure_ascii=False))
    except (TypeError, ValueError):
        output_size = len(str(result or ""))
    before = {
        "attempt": float(getattr(node, "attempts", 0) or 0),
        "elapsed_s": 0.0,
        "output_size": 0.0,
        "error_len": 0.0,
        "success": 0.0,
    }
    after = {
        "attempt": float(getattr(node, "attempts", 0) or 0),
        "elapsed_s": elapsed,
        "output_size": float(min(output_size, 200_000)),
        "error_len": float(len(str(getattr(node, "error", "") or ""))),
        "success": 1.0 if ok else 0.0,
    }
    return before, after
