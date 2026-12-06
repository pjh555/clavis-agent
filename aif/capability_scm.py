"""A small structural causal model for capability transitions.

Edges are learned from observed (before, action, after) transitions.  The model
supports do-style intervention and counterfactual scoring over the learned
feature graph; it is still a compact discrete SCM, not a general causal
discovery engine.
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

from .sqlite_store import sqlite_connection


@dataclass
class CausalEdge:
    cause: str
    effect: str
    count: int = 1
    total: int = 1

    @property
    def confidence(self) -> float:
        return self.count / max(1, self.total)

    def as_dict(self) -> dict[str, Any]:
        return {"cause": self.cause, "effect": self.effect,
                "count": self.count, "total": self.total,
                "confidence": round(self.confidence, 3)}


@dataclass
class SCMIntervention:
    capability: str
    state: set[str] = field(default_factory=set)
    effects: set[str] = field(default_factory=set)
    confidence: float = 0.0

    def as_dict(self) -> dict[str, Any]:
        return {"capability": self.capability, "state": sorted(self.state),
                "effects": sorted(self.effects),
                "confidence": round(self.confidence, 3)}


class StructuralCausalModel:
    def __init__(self, path: str | Path):
        self.path = Path(path).expanduser()
        self._ensure()

    def _ensure(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with sqlite_connection(self.path) as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS scm_edges (
                    cause TEXT NOT NULL,
                    effect TEXT NOT NULL,
                    count INTEGER NOT NULL DEFAULT 0,
                    total INTEGER NOT NULL DEFAULT 0,
                    updated_ts REAL NOT NULL,
                    PRIMARY KEY(cause, effect)
                )
            """)

    def observe(self, capability: str, before: Iterable[str],
                after: Iterable[str], *, ok: bool = True,
                missing: Iterable[str] = ()) -> None:
        before = set(str(item) for item in before)
        after = set(str(item) for item in after)
        now = time.time()
        with sqlite_connection(self.path) as db:
            for effect in after - before:
                self._upsert(db, capability, effect, 1, 1, now)
            for cause in missing:
                # A missing feature is associated with failure of the action.
                self._upsert(db, cause, capability + ":success", 0 if not ok else 1,
                             1, now)
            if ok:
                self._upsert(db, capability, "success", 1, 1, now)

    @staticmethod
    def _upsert(db, cause: str, effect: str, count: int, total: int,
                now: float) -> None:
        db.execute(
            "INSERT INTO scm_edges(cause,effect,count,total,updated_ts) "
            "VALUES(?,?,?,?,?) ON CONFLICT(cause,effect) DO UPDATE SET "
            "count=count+excluded.count,total=total+excluded.total,"
            "updated_ts=excluded.updated_ts",
            (str(cause), str(effect), int(count), int(total), now))

    def edges(self, cause: str = "") -> list[CausalEdge]:
        with sqlite_connection(self.path, rows=True) as db:
            if cause:
                rows = db.execute(
                    "SELECT * FROM scm_edges WHERE cause=?", (str(cause),)).fetchall()
            else:
                rows = db.execute("SELECT * FROM scm_edges").fetchall()
        return [CausalEdge(str(row["cause"]), str(row["effect"]),
                           int(row["count"] or 0), int(row["total"] or 0))
                for row in rows]

    def parents(self, effect: str) -> list[CausalEdge]:
        with sqlite_connection(self.path, rows=True) as db:
            rows = db.execute(
                "SELECT * FROM scm_edges WHERE effect=? AND cause NOT LIKE '%:success'",
                (str(effect),)).fetchall()
        return [CausalEdge(str(row["cause"]), str(row["effect"]),
                           int(row["count"] or 0), int(row["total"] or 0))
                for row in rows]

    def intervene(self, capability: str, state: Iterable[str] = (),
                  *, min_confidence: float = 0.45) -> SCMIntervention:
        current = set(str(item) for item in state)
        effects = set()
        confidence = 0.0
        for edge in self.edges(capability):
            if edge.effect.endswith(":success") or edge.effect == "success":
                continue
            if edge.confidence >= min_confidence:
                effects.add(edge.effect)
                confidence = max(confidence, edge.confidence)
        return SCMIntervention(capability, current | effects, effects, confidence)

    def counterfactual(self, capability: str, observed_effect: str,
                       state: Iterable[str] = ()) -> dict:
        intervention = self.intervene(capability, state)
        factual = observed_effect in intervention.effects
        return {"capability": capability, "effect": observed_effect,
                "factual": factual,
                "would_hold_under_intervention": factual,
                "confidence": intervention.confidence,
                "parents": [edge.as_dict() for edge in self.parents(observed_effect)]}

    def as_dict(self) -> dict[str, Any]:
        return {"edges": [edge.as_dict() for edge in self.edges()]}
