"""Case-based procedural memory for task plans.

The cases live in the unified :class:`aif.memory_hub.MemoryHub` under the
``plan`` namespace.  Successful plans are reusable templates (Voyager-style
skills); success/failure counts implement ExpeL-style case preference without
updating model parameters.
"""
from __future__ import annotations

import hashlib
import json
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Mapping

from ..memory_hub import MemoryHub
from .models import (
    NodeStatus, PlanStatus, TaskPlan, sanitize_execution_metadata,
)

_TOKEN = re.compile(r"[a-z0-9_]{2,}|[\u4e00-\u9fff]")
_STOP = frozenset((
    "the", "and", "for", "with", "this", "that", "from", "into", "然后", "接着",
    "打开", "请", "帮我", "一下", "一个", "的", "了", "和", "与", "在", "把",
))


@dataclass(frozen=True)
class MemoryHit:
    id: int
    goal: str
    plan: TaskPlan
    similarity: float
    success_count: int
    failure_count: int
    score: float

    @property
    def success_rate(self) -> float:
        total = self.success_count + self.failure_count
        return self.success_count / total if total else 0.0


class PlanMemory:
    def __init__(self, path: str | Path, *, embedder: Any | None = None):
        self.path = Path(path).expanduser()
        self.hub = MemoryHub(self.path, embedder=embedder)

    def remember(self, plan: TaskPlan, run: Any, *,
                 tools: Iterable[str] = ()) -> int:
        # Explicit window ids are request-bound. Answer plans are not replay
        # templates either: a similar goal may require different evidence.
        if plan.deliverable or any(node.text_handoff for node in plan.nodes):
            return 0
        status = getattr(run, "status", "")
        status_value = status.value if hasattr(status, "value") else str(status)
        success = status_value == PlanStatus.SUCCEEDED.value
        failure = status_value in (PlanStatus.FAILED.value,
                                   PlanStatus.CANCELLED.value,
                                   PlanStatus.UNCERTAIN.value)
        signature = _signature(plan.goal)
        tools_hash = _hash(sorted(str(item) for item in tools))
        plan_hash = _plan_hash(plan)
        key = signature + "|" + plan_hash
        existing = self.hub.get_by_key("plan", "case", key)
        meta = dict(existing.meta) if existing is not None else {}
        latency = int(max(0.0, float(getattr(run, "finished_at", 0) or 0)
                          - float(getattr(run, "started_at", 0) or 0)) * 1000)
        now = time.time()
        meta.update({
            "goal": plan.goal, "signature": signature,
            "tools_hash": tools_hash, "plan_hash": plan_hash,
            "success_count": int(meta.get("success_count") or 0)
            + (1 if success else 0),
            "failure_count": int(meta.get("failure_count") or 0)
            + (1 if failure else 0),
            "last_status": status_value, "latency_ms": latency,
            "created_at": float(meta.get("created_at") or now),
        })
        clean = _clean_plan(plan)
        return self.hub.put(
            "plan", "case", key,
            json.dumps(clean.as_dict(), ensure_ascii=False, default=str),
            source="plan-runtime", confidence=0.7, meta=meta,
        )

    def recall(self, goal: str, *, capabilities: Iterable[str] = (),
               limit: int = 5) -> list[MemoryHit]:
        tokens = _tokens(goal)
        hits: list[MemoryHit] = []
        for row in self.hub.recent("plan", limit=200):
            plan = TaskPlan.from_dict(_json(row.value, {}))
            similarity = _jaccard(tokens, _tokens(str(row.meta.get("goal") or "")))
            success = int(row.meta.get("success_count") or 0)
            failure = int(row.meta.get("failure_count") or 0)
            rate = success / (success + failure) if success + failure else 0.0
            score = 0.65 * similarity + 0.35 * rate
            if score <= 0:
                continue
            hits.append(MemoryHit(
                id=row.id, goal=str(row.meta.get("goal") or ""), plan=plan,
                similarity=similarity, success_count=success,
                failure_count=failure, score=score))
        hits.sort(key=lambda item: item.score, reverse=True)
        return hits[:max(1, int(limit))]

    def template(self, goal: str, *, capabilities: Iterable[str] = (),
                 min_similarity: float = 0.45,
                 min_success_rate: float = 0.5) -> TaskPlan | None:
        for hit in self.recall(goal, capabilities=capabilities, limit=5):
            if hit.plan.deliverable or any(node.text_handoff for node in hit.plan.nodes):
                continue
            if hit.similarity >= min_similarity and hit.success_rate >= min_success_rate:
                return hit.plan.fresh_copy(task_id="")
        return None

    def insights(self, goal: str, *, capabilities: Iterable[str] = (),
                 limit: int = 3) -> list[str]:
        hits = self.recall(goal, capabilities=capabilities, limit=limit)
        lines = []
        for hit in hits:
            lines.append(
                f"相似任务成功 {hit.success_count} 次/失败 {hit.failure_count} 次；"
                f"计划节点 {len(hit.plan.nodes)} 个")
        return lines

    def feedback(self, memory_id: int, *, positive: bool = True) -> bool:
        row = self.hub.get(int(memory_id))
        if row is None or row.namespace != "plan":
            return False
        meta = dict(row.meta)
        if positive:
            meta["success_count"] = int(meta.get("success_count") or 0) + 1
        else:
            meta["failure_count"] = int(meta.get("failure_count") or 0) + 1
        return self.hub.update(int(memory_id), meta=meta)

    def stats(self) -> dict[str, Any]:
        rows = self.hub.recent("plan", limit=100000)
        return {"cases": len(rows),
                "successes": sum(int(row.meta.get("success_count") or 0)
                                 for row in rows),
                "failures": sum(int(row.meta.get("failure_count") or 0)
                                for row in rows)}


def _signature(goal: str) -> str:
    return " ".join(sorted(_tokens(goal)))


def _tokens(text: str) -> set[str]:
    return {token for token in _TOKEN.findall(str(text or "").casefold())
            if token not in _STOP}


def _jaccard(left: set[str], right: set[str]) -> float:
    if not left or not right:
        return 0.0
    return len(left & right) / len(left | right)


def _hash(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)
        .encode("utf-8")).hexdigest()


def _plan_hash(plan: TaskPlan) -> str:
    payload = [
        {"id": node.id, "capability": node.capability,
         "arguments": node.arguments, "depends_on": list(node.depends_on),
         "resources": list(node.resources)}
        for node in plan.nodes
    ]
    return _hash(payload)


def _clean_plan(plan: TaskPlan) -> TaskPlan:
    clean = TaskPlan.from_dict(plan.as_dict())
    clean.metadata = sanitize_execution_metadata(clean.metadata)
    for node in clean.nodes:
        node.status = NodeStatus.PENDING
        node.attempts = 0
        node.result = None
        node.evidence = []
        node.error = ""
        node.started_at = 0.0
        node.finished_at = 0.0
        node.metadata = sanitize_execution_metadata(node.metadata)
    return clean


def _json(raw: Any, default: Any) -> Any:
    try:
        return json.loads(raw) if isinstance(raw, str) else (
            raw if raw is not None else default)
    except (TypeError, ValueError):
        return default
