"""General causal discovery over numeric execution traces.

The capability SCMs explain one capability's transition.  This module discovers
a graph *between* observed variables with a PC-style skeleton search:

1. start from a complete undirected graph
2. remove an edge when a conditional-independence test passes
3. orient unshielded colliders (v-structures)
4. apply the main Meek orientation rules
5. use ``before_*`` / ``after_*`` names as temporal orientation evidence

Both a linear partial-correlation test and a nonlinear kNN-residual test are
available.  This is still a practical discovery layer, not a claim of recovering
every latent causal structure from arbitrary data.
"""
from __future__ import annotations

import itertools
import json
import math
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Mapping

import numpy as np

from .sqlite_store import sqlite_connection


@dataclass
class CausalEdge:
    source: str
    target: str
    kind: str = "undirected"   # directed | undirected
    p_value: float = 1.0
    separating_set: tuple[str, ...] = ()
    latent_possible: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {"source": self.source, "target": self.target,
                "kind": self.kind, "p_value": round(self.p_value, 6),
                "separating_set": list(self.separating_set),
                "latent_possible": self.latent_possible}


@dataclass
class DiscoveryResult:
    context: str
    method: str
    samples: int
    variables: list[str] = field(default_factory=list)
    edges: list[CausalEdge] = field(default_factory=list)
    v_structures: list[tuple[str, str, str]] = field(default_factory=list)
    latent_hints: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {"context": self.context, "method": self.method,
                "samples": self.samples, "variables": list(self.variables),
                "edges": [edge.as_dict() for edge in self.edges],
                "v_structures": [list(item) for item in self.v_structures],
                "latent_hints": list(self.latent_hints)}


class CausalDiscovery:
    def __init__(self, path: str | Path, *, max_variables: int = 12,
                 max_samples: int = 1200):
        self.path = Path(path).expanduser()
        self.max_variables = max(2, int(max_variables))
        self.max_samples = max(20, int(max_samples))
        self._ensure()

    def _ensure(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with sqlite_connection(self.path) as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS causal_samples (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    context TEXT NOT NULL,
                    data TEXT NOT NULL,
                    created_ts REAL NOT NULL
                )
            """)
            db.execute("""
                CREATE INDEX IF NOT EXISTS causal_samples_context
                ON causal_samples(context, id)
            """)

    def observe(self, context: str, values: Mapping[str, float]) -> None:
        clean = {}
        for key, value in values.items():
            try:
                clean[str(key)] = float(value)
            except (TypeError, ValueError):
                continue
        if not clean:
            return
        with sqlite_connection(self.path) as db:
            db.execute(
                "INSERT INTO causal_samples(context,data,created_ts) "
                "VALUES(?,?,?)",
                (str(context), json.dumps(clean, ensure_ascii=False), time.time()))

    def observe_transition(self, context: str, before: Mapping[str, float],
                           after: Mapping[str, float]) -> None:
        values = {f"before_{key}": value for key, value in before.items()}
        values.update({f"after_{key}": value for key, value in after.items()})
        self.observe(context, values)

    def _load(self, context: str) -> tuple[list[str], np.ndarray]:
        with sqlite_connection(self.path, rows=True) as db:
            if context:
                rows = db.execute(
                    "SELECT data FROM causal_samples WHERE context=? "
                    "ORDER BY id DESC LIMIT ?",
                    (str(context), self.max_samples)).fetchall()
            else:
                rows = db.execute(
                    "SELECT data FROM causal_samples ORDER BY id DESC LIMIT ?",
                    (self.max_samples,)).fetchall()
        records = []
        for row in reversed(rows):
            try:
                value = json.loads(row["data"] or "{}")
            except (TypeError, ValueError):
                continue
            if isinstance(value, dict):
                records.append(value)
        if len(records) < 5:
            return [], np.zeros((0, 0))
        counts: dict[str, int] = {}
        for record in records:
            for key in record:
                counts[key] = counts.get(key, 0) + 1
        threshold = max(5, int(0.5 * len(records)))
        variables = sorted(key for key, count in counts.items()
                           if count >= threshold)
        variables = variables[:self.max_variables]
        if len(variables) < 2:
            return [], np.zeros((0, 0))
        matrix = np.zeros((len(records), len(variables)), dtype=np.float64)
        for row_index, record in enumerate(records):
            for column_index, key in enumerate(variables):
                matrix[row_index, column_index] = float(
                    record.get(key, 0.0) or 0.0)
        means = matrix.mean(axis=0)
        scales = matrix.std(axis=0)
        scales[scales < 1e-9] = 1.0
        return variables, (matrix - means) / scales

    @staticmethod
    def _partial_correlation(x: np.ndarray, y: np.ndarray,
                             z: np.ndarray | None) -> tuple[float, float]:
        if z is not None and z.size:
            design = np.column_stack([np.ones(len(x)), z])
            x = x - design @ np.linalg.lstsq(design, x, rcond=None)[0]
            y = y - design @ np.linalg.lstsq(design, y, rcond=None)[0]
        if x.std() < 1e-9 or y.std() < 1e-9:
            return 0.0, 1.0
        correlation = float(np.corrcoef(x, y)[0, 1])
        correlation = max(-0.999999, min(0.999999, correlation))
        degrees = len(x) - (0 if z is None else z.shape[1]) - 3
        if degrees <= 1:
            return correlation, 1.0
        statistic = math.atanh(correlation) * math.sqrt(degrees)
        p_value = math.erfc(abs(statistic) / math.sqrt(2.0))
        return correlation, p_value

    @staticmethod
    def _knn_residual(target: np.ndarray, conditions: np.ndarray | None,
                      neighbors: int = 5) -> np.ndarray:
        if conditions is None or not conditions.size:
            return target - target.mean()
        design = np.atleast_2d(conditions)
        if design.shape[0] != len(target):
            design = design.T
        distances = ((design[:, None, :] - design[None, :, :]) ** 2).sum(axis=2)
        np.fill_diagonal(distances, np.inf)
        count = min(max(1, int(neighbors)), max(1, len(target) - 1))
        indices = np.argpartition(distances, count - 1, axis=1)[:, :count]
        prediction = target[indices].mean(axis=1)
        return target - prediction

    @staticmethod
    def _distance_correlation(x: np.ndarray, y: np.ndarray) -> float:
        if len(x) < 3:
            return 0.0
        left = np.abs(x[:, None] - x[None, :])
        right = np.abs(y[:, None] - y[None, :])
        left = left - left.mean(axis=0, keepdims=True) - left.mean(
            axis=1, keepdims=True) + left.mean()
        right = right - right.mean(axis=0, keepdims=True) - right.mean(
            axis=1, keepdims=True) + right.mean()
        covariance = float((left * right).mean())
        variance_x = float((left * left).mean())
        variance_y = float((right * right).mean())
        denominator = math.sqrt(max(1e-18, variance_x * variance_y))
        return math.sqrt(max(0.0, covariance) / denominator)

    def _dcor_test(self, x: np.ndarray, y: np.ndarray,
                   permutations: int = 100) -> tuple[float, float]:
        limit = 240
        if len(x) > limit:
            index = np.linspace(0, len(x) - 1, limit).astype(int)
            x, y = x[index], y[index]
        observed = self._distance_correlation(x, y)
        rng = np.random.default_rng(17)
        exceed = 0
        for _ in range(max(4, int(permutations))):
            if self._distance_correlation(x, rng.permutation(y)) >= observed:
                exceed += 1
        return observed, (exceed + 1) / (max(4, int(permutations)) + 1)

    def _ci(self, x: np.ndarray, y: np.ndarray, z: np.ndarray | None,
            method: str) -> tuple[float, float]:
        if method == "linear":
            return self._partial_correlation(x, y, z)
        if z is None or not z.size:
            return self._dcor_test(x, y)
        x_residual = self._knn_residual(x, z)
        y_residual = self._knn_residual(y, z)
        return self._partial_correlation(x_residual, y_residual, None)

    def discover(self, context: str = "", *, alpha: float = 0.05,
                 max_cond: int = 2, method: str = "knn") -> DiscoveryResult:
        context = str(context or "")
        method = str(method or "knn").lower()
        if method not in ("linear", "knn"):
            method = "knn"
        variables, data = self._load(context)
        if len(variables) < 2:
            return DiscoveryResult(context, method, len(data))
        max_cond = max(0, min(int(max_cond), len(variables) - 2))
        adjacency = {index: set(range(len(variables))) - {index}
                     for index in range(len(variables))}
        separating: dict[tuple[int, int], tuple[int, ...]] = {}
        p_values: dict[tuple[int, int], float] = {}
        for depth in range(max_cond + 1):
            for left in range(len(variables)):
                for right in range(left + 1, len(variables)):
                    if right not in adjacency[left]:
                        continue
                    neighbors = (adjacency[left] | adjacency[right]) - {left, right}
                    if len(neighbors) < depth:
                        continue
                    removed = False
                    for subset in itertools.combinations(sorted(neighbors), depth):
                        z = data[:, subset] if subset else None
                        _correlation, p_value = self._ci(
                            data[:, left], data[:, right], z, method)
                        key = (left, right)
                        if key not in p_values or p_value > p_values[key]:
                            p_values[key] = p_value
                        if p_value > alpha:
                            adjacency[left].discard(right)
                            adjacency[right].discard(left)
                            separating[key] = tuple(subset)
                            removed = True
                            break
                    if removed:
                        continue

        # Edge state: "left->right", "right->left" or "undirected".
        states: dict[tuple[int, int], str] = {}
        for left in range(len(variables)):
            for right in adjacency[left]:
                if left < right:
                    states[(left, right)] = "undirected"

        def key(left: int, right: int) -> tuple[int, int]:
            return (left, right) if left < right else (right, left)

        def orient(source: int, target: int) -> bool:
            edge = key(source, target)
            if edge not in states:
                return False
            wanted = "left->right" if edge == (source, target) else "right->left"
            current = states[edge]
            if current == "undirected":
                states[edge] = wanted
                return True
            return current == wanted

        v_structures = []
        for middle in range(len(variables)):
            neighbors = sorted(adjacency[middle])
            for left, right in itertools.combinations(neighbors, 2):
                if right in adjacency[left]:
                    continue
                sepset = separating.get(key(left, right), ())
                if middle in sepset:
                    continue
                if orient(left, middle) and orient(right, middle):
                    v_structures.append((variables[left], variables[middle],
                                         variables[right]))

        # Temporal names give strong orientation evidence.
        for left, right in list(states):
            left_name, right_name = variables[left], variables[right]
            if left_name.startswith("before_") and right_name.startswith("after_"):
                orient(left, right)
            elif right_name.startswith("before_") and left_name.startswith("after_"):
                orient(right, left)

        # Meek R1: a->b, b-c, a not adjacent c  =>  b->c.
        for _ in range(len(variables)):
            changed = False
            for (left, right), state in list(states.items()):
                for source, target in ((left, right), (right, left)):
                    edge = key(source, target)
                    if states.get(edge) != (
                            "left->right" if edge == (source, target)
                            else "right->left"):
                        continue
                    for other in adjacency[target]:
                        if other == source or other == target:
                            continue
                        if source in adjacency[other]:
                            continue
                        if states.get(key(target, other)) == "undirected":
                            if orient(target, other):
                                changed = True
            if not changed:
                break

        edges = []
        for (left, right), state in sorted(states.items()):
            if state == "left->right":
                source, target = variables[left], variables[right]
            elif state == "right->left":
                source, target = variables[right], variables[left]
            else:
                source, target = variables[left], variables[right]
            edges.append(CausalEdge(
                source, target, "directed" if state != "undirected" else "undirected",
                p_values.get((left, right), 1.0),
                tuple(variables[item] for item in separating.get((left, right), ())),
                latent_possible=(state == "undirected")))
        latent = [f"{edge.source} ? {edge.target}" for edge in edges
                  if edge.latent_possible]
        return DiscoveryResult(context, method, len(data), variables, edges,
                               v_structures, latent)
