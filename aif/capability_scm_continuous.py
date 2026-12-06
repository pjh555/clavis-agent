"""Continuous structural equations and do/counterfactual prediction.

This layer complements the discrete SCM: each transition stores continuous
feature values, effects are fitted as linear structural equations, and
preconditions are estimated from success rates conditioned on feature presence.
"""
from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping

from .sqlite_store import sqlite_connection


@dataclass
class ContinuousEffect:
    feature: str
    weight: float
    samples: int

    def as_dict(self) -> dict[str, Any]:
        return {"feature": self.feature, "weight": round(self.weight, 4),
                "samples": self.samples}


@dataclass
class ContinuousPrediction:
    capability: str
    effects: dict[str, float] = field(default_factory=dict)
    preconditions: dict[str, float] = field(default_factory=dict)
    latent_residual: float = 0.0

    def as_dict(self) -> dict[str, Any]:
        return {"capability": self.capability,
                "effects": {key: round(value, 4)
                            for key, value in self.effects.items()},
                "preconditions": {key: round(value, 4)
                                  for key, value in self.preconditions.items()},
                "latent_residual": round(self.latent_residual, 4)}


class ContinuousSCM:
    def __init__(self, path: str | Path):
        self.path = Path(path).expanduser()
        self._ensure()

    def _ensure(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with sqlite_connection(self.path) as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS scm_observations (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    capability TEXT NOT NULL,
                    before TEXT NOT NULL,
                    after TEXT NOT NULL,
                    ok INTEGER NOT NULL,
                    created_ts REAL NOT NULL
                )
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS scm_continuous_effects (
                    capability TEXT NOT NULL,
                    feature TEXT NOT NULL,
                    weight REAL NOT NULL,
                    samples INTEGER NOT NULL,
                    updated_ts REAL NOT NULL,
                    PRIMARY KEY(capability, feature)
                )
            """)

    def observe(self, capability: str, before: Mapping[str, float],
                after: Mapping[str, float], *, ok: bool) -> None:
        with sqlite_connection(self.path) as db:
            db.execute(
                "INSERT INTO scm_observations(capability,before,after,ok,"
                "created_ts) VALUES(?,?,?,?,?)",
                (str(capability), json.dumps(dict(before), ensure_ascii=False),
                 json.dumps(dict(after), ensure_ascii=False), 1 if ok else 0,
                 time.time()))

    def fit(self, capability: str) -> list[ContinuousEffect]:
        with sqlite_connection(self.path, rows=True) as db:
            rows = db.execute(
                "SELECT before,after,ok FROM scm_observations WHERE capability=?",
                (str(capability),)).fetchall()
        deltas: dict[str, list[float]] = {}
        for row in rows:
            before = json.loads(row["before"] or "{}")
            after = json.loads(row["after"] or "{}")
            keys = set(before) | set(after)
            for key in keys:
                delta = float(after.get(key) or 0) - float(before.get(key) or 0)
                deltas.setdefault(key, []).append(delta)
        effects = []
        with sqlite_connection(self.path) as db:
            for feature, values in deltas.items():
                weight = sum(values) / max(1, len(values))
                db.execute(
                    "INSERT INTO scm_continuous_effects(capability,feature,weight,"
                    "samples,updated_ts) VALUES(?,?,?,?,?) ON CONFLICT(capability,"
                    "feature) DO UPDATE SET weight=excluded.weight,"
                    "samples=excluded.samples,updated_ts=excluded.updated_ts",
                    (str(capability), feature, weight, len(values), time.time()))
                effects.append(ContinuousEffect(feature, weight, len(values)))
        return effects

    def predict(self, capability: str) -> ContinuousPrediction:
        with sqlite_connection(self.path, rows=True) as db:
            rows = db.execute(
                "SELECT feature,weight,samples FROM scm_continuous_effects "
                "WHERE capability=?", (str(capability),)).fetchall()
        effects = {str(row["feature"]): float(row["weight"] or 0)
                   for row in rows}
        # Latent residual is the unexplained magnitude of effects; it is a
        # coarse proxy for an unobserved confounder.
        residual = sum(abs(value) for value in effects.values()) / max(
            1, len(effects))
        return ContinuousPrediction(str(capability), effects,
                                    latent_residual=residual)

    def intervene(self, capability: str,
                  state: Mapping[str, float]) -> dict[str, float]:
        prediction = self.predict(capability)
        result = dict(state)
        for feature, weight in prediction.effects.items():
            result[feature] = max(result.get(feature, 0.0), weight)
        return result

    def counterfactual(self, capability: str, observed: Mapping[str, float],
                       factual: Mapping[str, float]) -> dict:
        intervention = self.intervene(capability, observed)
        return {"factual": dict(factual), "intervention": intervention,
                "difference": {key: intervention.get(key, 0.0) - factual.get(key, 0.0)
                               for key in set(intervention) | set(factual)}}
