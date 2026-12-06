"""Nonparametric kernel SCM with latent residual abduction."""
from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping

import numpy as np

from .sqlite_store import sqlite_connection


@dataclass
class KernelSCMFit:
    capability: str
    features: list[str] = field(default_factory=list)
    x_train: list[list[float]] = field(default_factory=list)
    y_train: list[list[float]] = field(default_factory=list)
    alpha: list[list[float]] = field(default_factory=list)
    latent_loading: list[float] = field(default_factory=list)
    gamma: float = 1.0
    ridge: float = 0.01
    latent_strength: float = 0.0

    def as_dict(self) -> dict[str, Any]:
        return {"capability": self.capability, "features": self.features,
                "x_train": self.x_train, "y_train": self.y_train,
                "alpha": self.alpha, "latent_loading": self.latent_loading,
                "gamma": self.gamma, "ridge": self.ridge,
                "latent_strength": self.latent_strength}


class KernelSCM:
    def __init__(self, path: str | Path, *, gamma: float = 0.5,
                 ridge: float = 0.01):
        self.path = Path(path).expanduser()
        self.gamma = float(gamma)
        self.ridge = float(ridge)
        self._ensure()

    def _ensure(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with sqlite_connection(self.path) as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS scm_kernel_observations (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    capability TEXT NOT NULL,
                    before TEXT NOT NULL,
                    after TEXT NOT NULL,
                    created_ts REAL NOT NULL
                )
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS scm_kernel_fits (
                    capability TEXT PRIMARY KEY,
                    fit TEXT NOT NULL,
                    updated_ts REAL NOT NULL
                )
            """)

    def observe(self, capability: str, before: Mapping[str, float],
                after: Mapping[str, float]) -> None:
        keys = set(before) | set(after)
        with sqlite_connection(self.path) as db:
            db.execute(
                "INSERT INTO scm_kernel_observations(capability,before,after,"
                "created_ts) VALUES(?,?,?,?)",
                (str(capability),
                 json.dumps({key: float(before.get(key, 0.0)) for key in keys}),
                 json.dumps({key: float(after.get(key, 0.0)) for key in keys}),
                 time.time()))

    def _kernel(self, left: np.ndarray, right: np.ndarray) -> np.ndarray:
        left = np.atleast_2d(left)
        right = np.atleast_2d(right)
        sq = ((left[:, None, :] - right[None, :, :]) ** 2).sum(axis=2)
        return np.exp(-self.gamma * sq)

    def fit(self, capability: str) -> KernelSCMFit | None:
        with sqlite_connection(self.path, rows=True) as db:
            rows = db.execute(
                "SELECT before,after FROM scm_kernel_observations "
                "WHERE capability=?", (str(capability),)).fetchall()
        if len(rows) < 3:
            return None
        before = [json.loads(row["before"] or "{}") for row in rows]
        after = [json.loads(row["after"] or "{}") for row in rows]
        features = sorted(set().union(*(set(item) for item in before + after)))
        X = np.asarray([[float(item.get(feature, 0.0)) for feature in features]
                        for item in before], dtype=np.float64)
        Y = np.asarray([[float(item.get(feature, 0.0)) for feature in features]
                        for item in after], dtype=np.float64)
        K = self._kernel(X, X) + self.ridge * np.eye(len(X))
        alpha = np.linalg.solve(K, Y)
        residual = Y - K @ alpha
        try:
            _u, singular, vt = np.linalg.svd(residual, full_matrices=False)
            loading = vt[0] if len(singular) else np.zeros(len(features))
            strength = float(singular[0] / max(1.0, np.sqrt(len(rows))))
        except np.linalg.LinAlgError:
            loading = np.zeros(len(features))
            strength = 0.0
        fit = KernelSCMFit(str(capability), features, X.tolist(), Y.tolist(),
                           alpha.tolist(), loading.tolist(), self.gamma,
                           self.ridge, strength)
        with sqlite_connection(self.path) as db:
            db.execute(
                "INSERT INTO scm_kernel_fits(capability,fit,updated_ts) "
                "VALUES(?,?,?) ON CONFLICT(capability) DO UPDATE SET "
                "fit=excluded.fit,updated_ts=excluded.updated_ts",
                (str(capability), json.dumps(fit.as_dict(), ensure_ascii=False),
                 time.time()))
        return fit

    def get(self, capability: str) -> KernelSCMFit | None:
        with sqlite_connection(self.path, rows=True) as db:
            row = db.execute("SELECT fit FROM scm_kernel_fits WHERE capability=?",
                             (str(capability),)).fetchone()
        if row is None:
            return None
        data = json.loads(row["fit"] or "{}")
        return KernelSCMFit(
            str(data.get("capability") or capability),
            list(data.get("features") or []),
            list(data.get("x_train") or []),
            list(data.get("y_train") or []),
            list(data.get("alpha") or []),
            list(data.get("latent_loading") or []),
            float(data.get("gamma") or self.gamma),
            float(data.get("ridge") or self.ridge),
            float(data.get("latent_strength") or 0))

    def _predict_vector(self, fit: KernelSCMFit, state: Mapping[str, float],
                        latent: float = 0.0) -> np.ndarray:
        x = np.asarray([[float(state.get(feature, 0.0))
                         for feature in fit.features]], dtype=np.float64)
        train = np.asarray(fit.x_train, dtype=np.float64)
        alpha = np.asarray(fit.alpha, dtype=np.float64)
        mean = (self._kernel(x, train) @ alpha)[0]
        return mean + float(latent) * np.asarray(fit.latent_loading)

    def abduct(self, capability: str, observed: Mapping[str, float]) -> float:
        fit = self.get(capability)
        if fit is None or not fit.latent_loading:
            return 0.0
        predicted = self._predict_vector(fit, observed, 0.0)
        residual = np.asarray([float(observed.get(feature, 0.0))
                               for feature in fit.features]) - predicted
        loading = np.asarray(fit.latent_loading)
        norm = float(loading @ loading)
        return float((residual @ loading) / norm) if norm else 0.0

    def predict(self, capability: str, state: Mapping[str, float],
                *, latent: float = 0.0) -> dict[str, float]:
        fit = self.get(capability)
        if fit is None:
            return dict(state)
        output = self._predict_vector(fit, state, latent)
        result = dict(state)
        for index, feature in enumerate(fit.features):
            result[feature] = float(output[index])
        return result

    def counterfactual(self, capability: str, observed: Mapping[str, float],
                       interventions: Mapping[str, float] | None = None) -> dict[str, float]:
        latent = self.abduct(capability, observed)
        state = dict(observed)
        state.update({str(key): float(value)
                      for key, value in (interventions or {}).items()})
        return self.predict(capability, state, latent=latent)

    def do(self, capability: str, state: Mapping[str, float],
           interventions: Mapping[str, float]) -> dict[str, float]:
        """Apply a hard intervention and propagate through the kernel SCM."""
        modified = dict(state)
        modified.update({str(key): float(value)
                         for key, value in interventions.items()})
        return self.predict(capability, modified, latent=0.0)
