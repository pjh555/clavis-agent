"""Unified recall across facts, plans, skills, goals and user preferences."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

from .cognitive.core import CognitiveStore
from .memory_hub import MemoryHub
from .planning.memory import PlanMemory
from .skill_memory import SkillStore
from .user_model import UserModel
from .memory_conflict import ConflictStore, resolve_candidates
from .semantic_graph import (
    GNNResolver, SemanticGraphLearner, build_resolution_graph,
)

_TOKEN = re.compile(r"[a-z0-9]{2,}|[\u4e00-\u9fff]")


@dataclass(frozen=True)
class MemoryHit:
    source: str
    kind: str
    text: str
    score: float
    confidence: float = 0.7
    metadata: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {"source": self.source, "kind": self.kind,
                "text": self.text, "score": round(self.score, 3),
                "confidence": round(self.confidence, 3),
                "metadata": dict(self.metadata)}


class UnifiedMemory:
    def __init__(self, path: str | Path):
        self.path = Path(path).expanduser()
        self.hub = MemoryHub(self.path)
        self.plans = PlanMemory(self.path)
        self.skills = SkillStore(self.path)
        self.cognitive = CognitiveStore(self.path)
        self.user = UserModel(self.path)
        self.conflicts = ConflictStore(self.path)
        self.semantic_learner = SemanticGraphLearner(self.path)
        self.gnn_resolver = GNNResolver(self.path)
        self._resolution_graphs: dict[str, Any] = {}

    def recall(self, query: str, *, session_id: str = "", goal: str = "",
               limit: int = 12) -> list[MemoryHit]:
        query = str(query or "").strip()
        goal = str(goal or query)
        wanted = self._tokens(query or goal)
        hits: list[MemoryHit] = []
        try:
            for row in self.hub.search(query or goal, limit=max(4, limit)):
                hits.append(MemoryHit(
                    "fact", row.namespace,
                    f"{row.key}: {row.value}" if row.key else row.value,
                    float(row.score or 0.5), float(row.confidence or 0.7),
                    {"id": row.id, "source": row.source}))
        except Exception:
            pass
        try:
            for case in self.plans.recall(goal, limit=max(3, limit // 2)):
                hits.append(MemoryHit(
                    "plan", "case",
                    f"相似任务：{case.goal}（成功 {case.success_count}/"
                    f"失败 {case.failure_count}）",
                    float(case.score), 0.7,
                    {"plan_id": case.plan.plan_id,
                     "nodes": len(case.plan.nodes)}))
        except Exception:
            pass
        try:
            skill = self.skills.recall(goal)
            if skill is not None:
                hits.append(MemoryHit(
                    "skill", "control", skill.name, 0.8, 0.8,
                    {"skill_id": skill.skill_id,
                     "steps": len(skill.steps),
                     "successes": skill.successes}))
        except Exception:
            pass
        try:
            for lesson in self.cognitive.lessons(session_id, limit=8):
                text = str(lesson.get("text") or "")
                score = self._overlap(wanted, text)
                if score > 0:
                    hits.append(MemoryHit(
                        "lesson", str(lesson.get("kind") or "lesson"),
                        text, score, 0.65,
                        {"goal_id": lesson.get("goal_id", "")}))
        except Exception:
            pass
        try:
            for key, value in self.user.snapshot().get("preferences", {}).items():
                hits.append(MemoryHit("user", "preference",
                                      f"{key}: {value}", 0.55, 0.7,
                                      {"key": key}))
        except Exception:
            pass
        deduped: dict[tuple[str, str], MemoryHit] = {}
        for hit in hits:
            key = (hit.source, hit.text.casefold())
            current = deduped.get(key)
            if current is None or hit.score > current.score:
                deduped[key] = hit
        ranked = sorted(deduped.values(),
                        key=lambda item: (item.score, item.confidence),
                        reverse=True)
        return ranked[:max(1, int(limit))]

    def context_block(self, query: str, *, session_id: str = "",
                      goal: str = "", limit: int = 8) -> str:
        hits = self.recall(query, session_id=session_id, goal=goal, limit=limit)
        lines = [f"- [{hit.source}/{hit.kind}] {hit.text[:240]}"
                 for hit in hits]
        return ("Unified memory:\n" + "\n".join(lines))[:6000] if lines else ""

    def remember(self, namespace: str, kind: str, key: str, value: str, *,
                 source: str = "agent", confidence: float = 0.7,
                 ttl_days: float | None = None,
                 overwrite: bool = False) -> dict:
        existing = self.hub.get_by_key(namespace, kind, key)
        if (existing is not None and not overwrite
                and float(existing.confidence) > float(confidence)):
            return {"ok": False, "status": "conflict",
                    "existing_confidence": existing.confidence}
        meta = {"ttl_days": float(ttl_days)} if ttl_days else {}
        if ttl_days:
            meta["expires_at"] = __import__("time").time() + float(ttl_days) * 86400
        record_id = self.hub.put(namespace, kind, key, value, source=source,
                                 confidence=confidence, meta=meta)
        return {"ok": True, "status": "updated" if existing else "inserted",
                "record_id": record_id, "confidence": confidence}

    def remember_fact(self, key: str, value: str, *, source: str = "agent",
                      confidence: float = 0.7,
                      ttl_days: float | None = None) -> int:
        result = self.remember("knowledge", "fact", key, value,
                               source=source, confidence=confidence,
                               ttl_days=ttl_days)
        return int(result.get("record_id") or 0)

    def remember_preference(self, scope: str, key: str, value: str, *,
                            weight: float = 1.0) -> dict:
        existing = self.user.preferences.scores(scope, key)
        if existing:
            candidates = [(name, score, 0.0)
                          for name, score in existing.items()]
            candidates.append((value, float(weight), __import__("time").time()))
            winner, conflict = resolve_candidates(
                f"preference:{scope}", key, candidates, self.conflicts)
            if winner and winner != value:
                return {"ok": False, "status": "conflict",
                        "winner": winner, "conflict": conflict.as_dict()
                        if conflict else None}
        self.user.preferences.observe(scope, key, value, weight=weight)
        return {"ok": True, "status": "updated" if existing else "inserted",
                "value": value}

    def resolve_goal(self, goal: str) -> dict:
        plans = self.plans.recall(goal, limit=3)
        skill = self.skills.recall(goal)
        if not plans and skill is None:
            return {"ok": False, "error": "没有可复用的计划或技能"}
        plan = plans[0] if plans else None
        preferences = self.user.snapshot().get("preferences") or {}
        graph = build_resolution_graph(goal, plans, skill, preferences,
                                       self.semantic_learner)
        candidates = [f"plan:{index}" for index in range(len(plans))]
        if skill is not None:
            candidates.append("skill")
        resolution = graph.resolve("goal", candidates=candidates,
                                   resolver=self.gnn_resolver)
        self._resolution_graphs[goal] = graph
        winner = "skill" if resolution.winner == "skill" else "plan"
        loser = "plan" if winner == "skill" else "skill"
        self.conflicts.record(scope="goal", key=goal, winner=winner,
                              loser=loser, reason="semantic graph score")
        # Selection is evidence that the candidate was preferred, not that it
        # eventually succeeded.  ``observe_goal_outcome`` trains the GNN head
        # with the real outcome.
        self.semantic_learner.observe("goal", resolution.winner,
                                      "supports", success=True)
        return {"ok": True, "winner": winner,
                "resolution": resolution.as_dict(),
                "skill": skill.as_dict() if skill else None,
                "plan": plan.plan.as_dict() if plan else None}

    def observe_goal_outcome(self, goal: str, winner: str,
                             success: bool) -> float:
        candidate = str(winner)
        cached = self.gnn_resolver.cached_candidates("goal")
        if candidate not in cached:
            matches = [item for item in cached
                       if item.startswith(candidate + ":")]
            if matches:
                candidate = matches[0]
        self.gnn_resolver.observe("goal", candidate, success=success)
        graph = self._resolution_graphs.get(goal)
        node = graph.nodes.get(candidate) if graph is not None else None
        features = node.meta.get("features") if node is not None else None
        if isinstance(features, dict):
            self.semantic_learner.observe_features(
                "supports", features, success=success)
        return self.semantic_learner.observe("goal", candidate, "supports",
                                             success=success)

    def expire(self, *, default_ttl_days: float = 0.0) -> int:
        removed = self.hub.expire(default_ttl_days=default_ttl_days)
        if default_ttl_days > 0:
            removed += self.skills.expire(default_ttl_days)
            removed += self.user.preferences.expire(default_ttl_days)
            removed += self.cognitive.expire(default_ttl_days)
        return removed

    @staticmethod
    def _tokens(value: str) -> set[str]:
        return set(_TOKEN.findall(str(value or "").casefold()))

    @classmethod
    def _overlap(cls, wanted: set[str], text: str) -> float:
        if not wanted:
            return 0.0
        return len(wanted & cls._tokens(text)) / max(1, len(wanted))
