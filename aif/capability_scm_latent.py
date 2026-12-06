"""Linear-Gaussian SCM with an explicit latent confounder.

Variables are continuous feature maps plus a binary capability intervention.
The model fits structural equations with ridge regression, estimates a shared
latent factor from residual covariance, and supports abduction / action /
prediction (Pearl's three steps) for counterfactuals.
"""
from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping

import numpy as np

from .sqlite_store import sqlite_connection


@dataclass
class LatentSCMFit:
    capability: str
    features: list[str] = field(default_factory=list)
    weights: list[list[float]] = field(default_factory=list)
    intercept: list[float] = field(default_factory=list)
    latent_loading: list[float] = field(default_factory=list)
    samples: int = 0
    latent_strength: float = 0.0

    def as_dict(self) -> dict[str, Any]:
        return {"capability": self.capability, "features": list(self.features),
                "weights": self.weights, "intercept": self.intercept,
                "latent_loading": self.latent_loading,
                "samples": self.samples,
                "latent_strength": round(self.latent_strength, 4)}


class LatentSCM:
    def __init__(self, path: str | Path, *, ridge: float = 0.1):
        self.path = Path(path).expanduser()
        self.ridge = float(ridge)
        self._ensure()

    def _ensure(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with sqlite_connection(self.path) as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS scm_latent_observations (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    capability TEXT NOT NULL,
                    before TEXT NOT NULL,
                    after TEXT NOT NULL,
                    action REAL NOT NULL,
                    created_ts REAL NOT NULL
                )
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS scm_latent_fits (
                    capability TEXT PRIMARY KEY,
                    fit TEXT NOT NULL,
                    updated_ts REAL NOT NULL
                )
            """)

    def observe(self, capability: str, before: Mapping[str, float],
                after: Mapping[str, float], *, action: float = 1.0) -> None:
        keys = set(before) | set(after)
        before_full = {key: float(before.get(key, 0.0)) for key in keys}
        after_full = {key: float(after.get(key, 0.0)) for key in keys}
        with sqlite_connection(self.path) as db:
            db.execute(
                "INSERT INTO scm_latent_observations(capability,before,after,"
                "action,created_ts) VALUES(?,?,?,?,?)",
                (str(capability), json.dumps(before_full, ensure_ascii=False),
                 json.dumps(after_full, ensure_ascii=False), float(action),
                 time.time()))

    def fit(self, capability: str) -> LatentSCMFit | None:
        with sqlite_connection(self.path, rows=True) as db:
            rows = db.execute(
                "SELECT before,after,action FROM scm_latent_observations "
                "WHERE capability=?", (str(capability),)).fetchall()
        if len(rows) < 2:
            return None
        before = [json.loads(row["before"] or "{}") for row in rows]
        after = [json.loads(row["after"] or "{}") for row in rows]
        features = sorted(set().union(*(set(item) for item in before + after)))
        X = np.asarray([[1.0, float(rows[index]["action"] or 0.0)] +
                        [float(before[index].get(feature, 0.0))
                         for feature in features]
                        for index in range(len(rows))], dtype=np.float64)
        Y = np.asarray([[float(after[index].get(feature, 0.0))
                         for feature in features]
                        for index in range(len(rows))], dtype=np.float64)
        reg = self.ridge * np.eye(X.shape[1])
        beta = np.linalg.solve(X.T @ X + reg, X.T @ Y)
        residual = Y - X @ beta
        # First principal component of residual covariance is the latent
        # confounder direction; its singular value is latent strength.
        try:
            _u, singular, vt = np.linalg.svd(residual, full_matrices=False)
            loading = vt[0] if len(singular) else np.zeros(len(features))
            strength = float(singular[0] / max(1.0, np.sqrt(len(rows))))
        except np.linalg.LinAlgError:
            loading = np.zeros(len(features))
            strength = 0.0
        fit = LatentSCMFit(
            str(capability), features, beta.T.tolist(),
            beta[0].tolist(), loading.tolist(), len(rows), strength)
        with sqlite_connection(self.path) as db:
            db.execute(
                "INSERT INTO scm_latent_fits(capability,fit,updated_ts) "
                "VALUES(?,?,?) ON CONFLICT(capability) DO UPDATE SET "
                "fit=excluded.fit,updated_ts=excluded.updated_ts",
                (str(capability), json.dumps(fit.as_dict(), ensure_ascii=False),
                 time.time()))
        return fit

    def get(self, capability: str) -> LatentSCMFit | None:
        with sqlite_connection(self.path, rows=True) as db:
            row = db.execute(
                "SELECT fit FROM scm_latent_fits WHERE capability=?",
                (str(capability),)).fetchone()
        if row is None:
            return None
        data = json.loads(row["fit"] or "{}")
        return LatentSCMFit(
            str(data.get("capability") or capability),
            list(data.get("features") or []),
            list(data.get("weights") or []),
            list(data.get("intercept") or []),
            list(data.get("latent_loading") or []),
            int(data.get("samples") or 0),
            float(data.get("latent_strength") or 0))

    def abduct(self, capability: str, observed: Mapping[str, float]) -> float:
        fit = self.get(capability)
        if fit is None or not fit.latent_loading:
            return 0.0
        residual = np.asarray([float(observed.get(feature, 0.0))
                               for feature in fit.features]) - np.asarray(
            fit.intercept)
        loading = np.asarray(fit.latent_loading)
        norm = float(loading @ loading)
        return float((residual @ loading) / norm) if norm else 0.0

    def predict(self, capability: str, state: Mapping[str, float],
                *, action: float = 1.0, latent: float = 0.0) -> dict[str, float]:
        fit = self.get(capability)
        if fit is None:
            return dict(state)
        vector = np.asarray([1.0, float(action)] +
                            [float(state.get(feature, 0.0))
                             for feature in fit.features])
        output = np.asarray(fit.weights) @ vector + np.asarray(
            fit.intercept) + float(latent) * np.asarray(fit.latent_loading)
        result = dict(state)
        for index, feature in enumerate(fit.features):
            result[feature] = float(output[index])
        return result

    def counterfactual(self, capability: str, observed: Mapping[str, float],
                       *, action: float = 1.0) -> dict[str, float]:
        latent = self.abduct(capability, observed)
        return self.predict(capability, observed, action=action, latent=latent)
