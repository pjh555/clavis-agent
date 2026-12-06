"""Graph-based resolution over goals, plans, skills and preferences."""
from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

import numpy as np

from .sqlite_store import sqlite_connection


@dataclass
class GraphNode:
    id: str
    kind: str
    label: str
    weight: float = 0.5
    meta: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {"id": self.id, "kind": self.kind, "label": self.label,
                "weight": self.weight, "meta": dict(self.meta)}


@dataclass(frozen=True)
class GraphEdge:
    source: str
    target: str
    relation: str
    weight: float = 1.0


@dataclass
class Resolution:
    winner: str
    kind: str
    score: float
    scores: dict[str, float] = field(default_factory=dict)
    graph: dict[str, Any] = field(default_factory=dict)
    resolver: str = "pagerank"

    def as_dict(self) -> dict[str, Any]:
        return {"winner": self.winner, "kind": self.kind,
                "score": round(self.score, 3),
                "scores": {key: round(value, 3)
                           for key, value in self.scores.items()},
                "graph": self.graph, "resolver": self.resolver}


class SemanticGraph:
    def __init__(self):
        self.nodes: dict[str, GraphNode] = {}
        self.edges: list[GraphEdge] = []

    def add_node(self, node: GraphNode) -> None:
        self.nodes[node.id] = node

    def add_edge(self, source: str, target: str, relation: str,
                 weight: float = 1.0) -> None:
        if source in self.nodes and target in self.nodes:
            self.edges.append(GraphEdge(source, target, relation, float(weight)))

    def propagate(self, source: str, *, iterations: int = 20,
                  damping: float = 0.85) -> dict[str, float]:
        scores = {node_id: 0.0 for node_id in self.nodes}
        if source not in scores:
            return scores
        scores[source] = 1.0
        outgoing: dict[str, list[GraphEdge]] = {}
        for edge in self.edges:
            outgoing.setdefault(edge.source, []).append(edge)
        for _ in range(max(1, int(iterations))):
            updated = {node_id: (1.0 - damping) / max(1, len(scores))
                       for node_id in self.nodes}
            for node_id, value in scores.items():
                edges = outgoing.get(node_id, [])
                if not edges:
                    continue
                total = sum(max(0.0, edge.weight) for edge in edges) or 1.0
                for edge in edges:
                    target = self.nodes.get(edge.target)
                    if target is None:
                        continue
                    updated[edge.target] += (damping * value *
                                             max(0.0, edge.weight) / total)
            scores = updated
        return scores

    def resolve(self, source: str, *, candidates: Iterable[str],
                resolver: Any | None = None) -> Resolution:
        if resolver is not None:
            return resolver.resolve(self, source, candidates)
        scores = self.propagate(source)
        wanted = [node_id for node_id in candidates if node_id in scores]
        if not wanted:
            return Resolution("", "", 0.0, scores, self.as_dict())
        winner = max(wanted, key=lambda node_id: (scores.get(node_id, 0.0),
                                                  self.nodes[node_id].weight))
        return Resolution(winner, self.nodes[winner].kind,
                          scores.get(winner, 0.0), scores, self.as_dict())

    def as_dict(self) -> dict[str, Any]:
        return {"nodes": [node.as_dict() for node in self.nodes.values()],
                "edges": [{"source": edge.source, "target": edge.target,
                           "relation": edge.relation,
                           "weight": edge.weight} for edge in self.edges]}


class SemanticGraphLearner:
    def __init__(self, path: str | Path):
        self.path = Path(path).expanduser()
        self._ensure()

    def _ensure(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with sqlite_connection(self.path) as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS semantic_model_weights (
                    relation TEXT NOT NULL,
                    feature TEXT NOT NULL,
                    weight REAL NOT NULL DEFAULT 0,
                    updates INTEGER NOT NULL DEFAULT 0,
                    updated_ts REAL NOT NULL,
                    PRIMARY KEY(relation, feature)
                )
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS semantic_edge_weights (
                    source TEXT NOT NULL,
                    target TEXT NOT NULL,
                    relation TEXT NOT NULL,
                    weight REAL NOT NULL DEFAULT 0.5,
                    updates INTEGER NOT NULL DEFAULT 0,
                    updated_ts REAL NOT NULL,
                    PRIMARY KEY(source, target, relation)
                )
            """)

    def weight(self, source: str, target: str, relation: str,
               default: float = 1.0) -> float:
        with sqlite_connection(self.path, rows=True) as db:
            row = db.execute(
                "SELECT weight FROM semantic_edge_weights WHERE source=? "
                "AND target=? AND relation=?", (source, target, relation)).fetchone()
        return float(row["weight"]) if row else float(default)

    def score(self, relation: str, features: dict[str, float]) -> float:
        with sqlite_connection(self.path, rows=True) as db:
            rows = db.execute(
                "SELECT feature,weight FROM semantic_model_weights WHERE relation=?",
                (str(relation),)).fetchall()
        weights = {str(row["feature"]): float(row["weight"] or 0)
                   for row in rows}
        z = weights.get("bias", 0.0)
        for key, value in features.items():
            z += weights.get(str(key), 0.0) * float(value)
        return 1.0 / (1.0 + __import__("math").exp(-max(-30, min(30, z))))

    def observe_features(self, relation: str, features: dict[str, float],
                         *, success: bool, learning_rate: float = 0.05) -> None:
        prediction = self.score(relation, features)
        error = (1.0 if success else 0.0) - prediction
        with sqlite_connection(self.path, rows=True) as db:
            for key, value in {"bias": 1.0, **features}.items():
                row = db.execute(
                    "SELECT weight,updates FROM semantic_model_weights "
                    "WHERE relation=? AND feature=?", (relation, key)).fetchone()
                weight = float(row["weight"] or 0) if row else 0.0
                updates = int(row["updates"] or 0) if row else 0
                weight += learning_rate * error * float(value)
                db.execute(
                    "INSERT INTO semantic_model_weights(relation,feature,weight,"
                    "updates,updated_ts) VALUES(?,?,?,?,?) ON CONFLICT(relation,"
                    "feature) DO UPDATE SET weight=excluded.weight,"
                    "updates=excluded.updates,updated_ts=excluded.updated_ts",
                    (relation, key, weight, updates + 1, __import__("time").time()))

    def observe(self, source: str, target: str, relation: str,
                *, success: bool, learning_rate: float = 0.08) -> float:
        with sqlite_connection(self.path, rows=True) as db:
            row = db.execute(
                "SELECT weight,updates FROM semantic_edge_weights WHERE "
                "source=? AND target=? AND relation=?",
                (source, target, relation)).fetchone()
            weight = float(row["weight"]) if row else 0.5
            updates = int(row["updates"]) if row else 0
            weight = max(0.0, min(2.0, weight + learning_rate * (1 if success else -1)))
            db.execute(
                "INSERT INTO semantic_edge_weights(source,target,relation,weight,"
                "updates,updated_ts) VALUES(?,?,?,?,?,?) ON CONFLICT(source,target,"
                "relation) DO UPDATE SET weight=excluded.weight,"
                "updates=excluded.updates,updated_ts=excluded.updated_ts",
                (source, target, relation, weight, updates + 1, __import__("time").time()))
        return weight


    def snapshot(self, limit: int = 200) -> dict[str, Any]:
        with sqlite_connection(self.path, rows=True) as db:
            edges = db.execute(
                "SELECT source,target,relation,weight,updates "
                "FROM semantic_edge_weights ORDER BY updated_ts DESC LIMIT ?",
                (max(1, int(limit)),)).fetchall()
            features = db.execute(
                "SELECT relation,feature,weight,updates "
                "FROM semantic_model_weights ORDER BY updated_ts DESC LIMIT ?",
                (max(1, int(limit)),)).fetchall()
        return {
            "edge_weights": [
                {"source": row["source"], "target": row["target"],
                 "relation": row["relation"], "weight": float(row["weight"]),
                 "updates": int(row["updates"])} for row in edges],
            "feature_weights": [
                {"relation": row["relation"], "feature": row["feature"],
                 "weight": float(row["weight"]),
                 "updates": int(row["updates"])} for row in features],
        }


_NODE_KINDS = ("goal", "plan", "skill", "preference", "other")
_RELATIONS = ("supports", "preference", "prefers", "other")


class GNNResolver:
    """A heterogeneous graph-attention resolver over plans, skills and goals.

    Nodes carry structural features (kind, weight, success/failure history and
    degree).  Typed edges carry learned weights from ``SemanticGraphLearner``.
    Each layer uses relation-specific transforms and attention over incoming
    messages, then a residual tanh update.  The final head is trained online
    from goal outcomes.  The graph is still built by the planner; the GNN
    replaces the PageRank scoring step, not graph creation.
    """

    def __init__(self, path: str | Path, *, hidden: int = 32,
                 layers: int = 3, learning_rate: float = 0.02):
        self.path = Path(path).expanduser()
        self.hidden = max(8, int(hidden))
        self.layers = max(1, int(layers))
        self.learning_rate = float(learning_rate)
        self.feature_size = 1 + len(_NODE_KINDS) + 5
        rng = np.random.default_rng(23)
        self.w_self = []
        self.w_rel = []
        self.a_src = []
        self.a_dst = []
        self.b = []
        for layer in range(self.layers):
            in_dim = self.feature_size if layer == 0 else self.hidden
            self.w_self.append(rng.normal(0, 0.12, (in_dim, self.hidden)))
            self.w_rel.append(rng.normal(
                0, 0.10, (len(_RELATIONS), in_dim, self.hidden)))
            self.a_src.append(rng.normal(0, 0.10,
                                         (len(_RELATIONS), self.hidden)))
            self.a_dst.append(rng.normal(0, 0.10,
                                         (len(_RELATIONS), in_dim)))
            self.b.append(np.zeros(self.hidden))
        self.w_head = rng.normal(0, 0.10, self.hidden)
        self.updates = 0
        self._cache: dict[str, list[dict[str, Any]]] = {}
        self._ensure()
        self._load()

    def _ensure(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with sqlite_connection(self.path) as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS gnn_state (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    updated_ts REAL NOT NULL
                )
            """)

    def _load(self) -> None:
        with sqlite_connection(self.path, rows=True) as db:
            rows = db.execute("SELECT key,value FROM gnn_state").fetchall()
        values = {}
        for row in rows:
            try:
                values[str(row["key"])] = json.loads(row["value"])
            except (TypeError, ValueError):
                continue
        for layer in range(self.layers):
            for key, attribute in (
                    (f"w_self_{layer}", self.w_self),
                    (f"w_rel_{layer}", self.w_rel),
                    (f"a_src_{layer}", self.a_src),
                    (f"a_dst_{layer}", self.a_dst),
                    (f"b_{layer}", self.b)):
                if key not in values:
                    continue
                array = np.asarray(values[key], dtype=np.float64)
                if array.shape == attribute[layer].shape:
                    attribute[layer] = array
        if "w_head" in values:
            array = np.asarray(values["w_head"], dtype=np.float64)
            if array.shape == self.w_head.shape:
                self.w_head = array
        if "updates" in values:
            self.updates = int(values["updates"] or 0)

    def _save(self) -> None:
        entries = {"w_head": self.w_head.tolist(),
                   "updates": self.updates,
                   "architecture": {
                       "hidden": self.hidden, "layers": self.layers,
                       "attention": True, "relations": list(_RELATIONS),
                   }}
        for layer in range(self.layers):
            entries[f"w_self_{layer}"] = self.w_self[layer].tolist()
            entries[f"w_rel_{layer}"] = self.w_rel[layer].tolist()
            entries[f"a_src_{layer}"] = self.a_src[layer].tolist()
            entries[f"a_dst_{layer}"] = self.a_dst[layer].tolist()
            entries[f"b_{layer}"] = self.b[layer].tolist()
        with sqlite_connection(self.path) as db:
            for key, value in entries.items():
                db.execute(
                    "INSERT INTO gnn_state(key,value,updated_ts) VALUES(?,?,?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value,"
                    "updated_ts=excluded.updated_ts",
                    (key, json.dumps(value), time.time()))

    @staticmethod
    def _relation_index(relation: str) -> int:
        try:
            return _RELATIONS.index(str(relation))
        except ValueError:
            return len(_RELATIONS) - 1

    def _features(self, graph: SemanticGraph) -> dict[str, np.ndarray]:
        degree = {node_id: 0 for node_id in graph.nodes}
        for edge in graph.edges:
            if edge.source in degree:
                degree[edge.source] += 1
            if edge.target in degree:
                degree[edge.target] += 1
        maximum = max(1, max(degree.values(), default=1))
        result = {}
        for node_id, node in graph.nodes.items():
            kind = node.kind if node.kind in _NODE_KINDS else "other"
            onehot = [1.0 if value == kind else 0.0 for value in _NODE_KINDS]
            meta = node.meta or {}
            successes = float(meta.get("success", meta.get("successes", 0)) or 0)
            failures = float(meta.get("failure", meta.get("failures", 0)) or 0)
            result[node_id] = np.asarray(
                [1.0] + onehot + [
                    float(node.weight),
                    float(np.log1p(max(0.0, successes))),
                    float(np.log1p(max(0.0, failures))),
                    degree[node_id] / maximum,
                    float(len(graph.edges)) / max(1.0, len(graph.nodes)),
                ], dtype=np.float64)
        return result

    @staticmethod
    def _softmax(values: np.ndarray) -> np.ndarray:
        values = values - values.max()
        exponent = np.exp(values)
        return exponent / max(1e-12, exponent.sum())

    def _message(self, hidden: np.ndarray, source: int, target: int,
                 relation: int, weight: float, layer: int) -> tuple[np.ndarray,
                                                                    float]:
        transformed = hidden[source] @ self.w_rel[layer][relation]
        score = float(transformed @ self.a_src[layer][relation] +
                      hidden[target] @ self.a_dst[layer][relation])
        score = max(0.0, score) if score >= 0 else 0.2 * score
        score += np.log(max(1e-6, weight))
        return transformed, score

    def _forward(self, graph: SemanticGraph):
        ids = list(graph.nodes)
        if not ids:
            return [], {}, np.zeros((0, self.hidden)), np.zeros(0)
        index = {node_id: position for position, node_id in enumerate(ids)}
        features = self._features(graph)
        hidden = np.stack([features[node_id] for node_id in ids])
        incoming: list[list[tuple[int, int, float]]] = [[] for _ in ids]
        for edge in graph.edges:
            source = index.get(edge.source)
            target = index.get(edge.target)
            if source is None or target is None:
                continue
            incoming[target].append((source, self._relation_index(edge.relation),
                                     max(1e-6, float(edge.weight))))
        for layer in range(self.layers):
            aggregate = np.zeros((len(ids), self.hidden), dtype=np.float64)
            for target, messages in enumerate(incoming):
                if not messages:
                    continue
                transformed = []
                scores = []
                for source, relation, weight in messages:
                    message, score = self._message(
                        hidden, source, target, relation, weight, layer)
                    transformed.append(message)
                    scores.append(score)
                weights = self._softmax(np.asarray(scores))
                aggregate[target] = np.sum(
                    np.asarray(transformed) * weights[:, None], axis=0)
            update = np.tanh(hidden @ self.w_self[layer] + aggregate +
                             self.b[layer])
            if layer > 0:
                update = 0.5 * update + 0.5 * hidden
            hidden = update
        logits = hidden @ self.w_head
        return ids, index, hidden, logits

    def resolve(self, graph: SemanticGraph, source: str,
                candidates: Iterable[str]) -> Resolution:
        ids, index, hidden, logits = self._forward(graph)
        wanted = [node_id for node_id in candidates if node_id in index]
        if not wanted:
            return Resolution("", "", 0.0, {}, graph.as_dict(), "gnn-attention")
        values = np.asarray([logits[index[node_id]] for node_id in wanted])
        probabilities = self._softmax(values)
        scores = {node_id: float(probabilities[position])
                  for position, node_id in enumerate(wanted)}
        winner = max(wanted, key=lambda node_id: (scores[node_id],
                                                  graph.nodes[node_id].weight))
        entries = self._cache.setdefault(str(source), [])
        entries.append({
            "ids": wanted,
            "hidden": hidden[[index[node_id] for node_id in wanted]],
            "probabilities": probabilities,
        })
        if len(entries) > 32:
            del entries[0]
        return Resolution(winner, graph.nodes[winner].kind, scores[winner],
                          scores, graph.as_dict(), "gnn-attention")

    def observe(self, source: str, winner: str, *, success: bool,
                learning_rate: float | None = None) -> dict[str, Any]:
        entries = self._cache.get(str(source)) or []
        cached = next((entry for entry in reversed(entries)
                       if winner in entry["ids"]), None)
        if not cached:
            return {"updated": False, "updates": self.updates}
        ids = cached["ids"]
        index = ids.index(winner)
        hidden = np.asarray(cached["hidden"], dtype=np.float64)
        probabilities = np.asarray(cached["probabilities"], dtype=np.float64)
        probability = float(probabilities[index])
        error = (1.0 if success else 0.0) - probability
        baseline = probabilities @ hidden
        gradient = error * (hidden[index] - baseline)
        rate = self.learning_rate if learning_rate is None else float(learning_rate)
        self.w_head += rate * gradient
        self.updates += 1
        self._save()
        return {"updated": True, "probability": probability,
                "error": error, "updates": self.updates}

    def cached_candidates(self, source: str) -> list[str]:
        entries = self._cache.get(str(source)) or []
        seen: list[str] = []
        for entry in reversed(entries):
            for node_id in entry["ids"]:
                if node_id not in seen:
                    seen.append(node_id)
        return seen

    def snapshot(self) -> dict[str, Any]:
        return {"resolver": "gnn-attention", "updates": self.updates,
                "hidden": self.hidden, "layers": self.layers,
                "attention": True,
                "parameters": sum(array.size for array in
                                  self.w_self + self.w_rel + self.a_src +
                                  self.a_dst + self.b) + self.w_head.size,
                "node_kinds": list(_NODE_KINDS),
                "relations": list(_RELATIONS),
                "head_norm": float(np.linalg.norm(self.w_head)),
                "cached_sources": len(self._cache)}


def build_resolution_graph(goal: str, plans: Iterable[Any],
                           skill: Any, preferences: dict[str, str],
                           learner: SemanticGraphLearner | None = None) -> SemanticGraph:
    graph = SemanticGraph()
    graph.add_node(GraphNode("goal", "goal", str(goal), 1.0))
    plan_nodes = []
    for index, case in enumerate(plans or ()):
        node_id = f"plan:{index}"
        plan_nodes.append(node_id)
        graph.add_node(GraphNode(
            node_id, "plan", str(getattr(case, "goal", goal)),
            float(getattr(case, "score", 0.5)),
            {"success": getattr(case, "success_count", 0),
             "failure": getattr(case, "failure_count", 0)}))
        features = {"candidate_score": max(0.0, float(getattr(case, "score", 0.5))),
                    "goal_overlap": _overlap(goal, str(getattr(case, "goal", ""))),
                    "success_rate": (float(getattr(case, "success_count", 0)) /
                                     max(1, getattr(case, "success_count", 0) +
                                         getattr(case, "failure_count", 0)))}
        weight = _support_weight(learner, "goal", node_id, features)
        graph.add_edge("goal", node_id, "supports", weight)
        graph.nodes[node_id].meta["features"] = dict(features)
    skill_id = ""
    if skill is not None:
        skill_id = "skill"
        rate = float(skill.successes) / max(1, skill.successes + skill.failures)
        graph.add_node(GraphNode(skill_id, "skill", str(skill.name), rate,
                                 {"successes": skill.successes,
                                  "failures": skill.failures}))
        features = {"candidate_score": rate, "goal_overlap": _overlap(goal, skill.name),
                    "success_rate": rate}
        weight = _support_weight(learner, "goal", skill_id, features)
        graph.add_edge("goal", skill_id, "supports", weight)
        graph.nodes[skill_id].meta["features"] = dict(features)
    for key, value in (preferences or {}).items():
        pref_id = "pref:" + str(key)
        graph.add_node(GraphNode(pref_id, "preference", f"{key}: {value}", 0.7))
        graph.add_edge("goal", pref_id, "preference", 0.5)
        for candidate in plan_nodes + ([skill_id] if skill_id else []):
            label = graph.nodes[candidate].label.casefold()
            if str(value).casefold() in label:
                graph.add_edge(pref_id, candidate, "prefers", 1.2)
                graph.add_edge("goal", candidate, "preference", 1.0)
    return graph


def _support_weight(learner: SemanticGraphLearner | None, source: str,
                    target: str, features: dict[str, float]) -> float:
    if learner is None:
        return max(0.05, float(features.get("candidate_score", 0.5)))
    feature_score = learner.score("supports", features)
    edge_score = learner.weight(source, target, "supports", feature_score)
    return max(0.05, min(2.0, 0.6 * feature_score + 0.4 * edge_score))


def _overlap(left: str, right: str) -> float:
    import re
    tokens = lambda value: set(re.findall(r"[a-z0-9]+|[\u4e00-\u9fff]",
                                          str(value or "").casefold()))
    a, b = tokens(left), tokens(right)
    return len(a & b) / max(1, len(a | b))
