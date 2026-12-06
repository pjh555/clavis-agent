"""Candidate generation, deterministic scoring and repair for task plans.

This is the planning-quality layer: sample several plans, reject invalid ones,
score coverage/efficiency/parallelism, and prefer a reusable memory template
when it has a good historical record.  The model is only a proposal source;
the ranking and validation are local and reproducible.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Iterable, Mapping

from .models import TaskPlan
from .planner import PlanPlanner, PlanUnavailable, capability_names


@dataclass(frozen=True)
class PlanScore:
    total: float
    validity: float
    coverage: float
    efficiency: float
    parallelism: float
    reasons: tuple[str, ...] = ()
    value: float = 0.0

    def as_dict(self) -> dict[str, Any]:
        return {"total": round(self.total, 4),
                "validity": round(self.validity, 4),
                "coverage": round(self.coverage, 4),
                "efficiency": round(self.efficiency, 4),
                "parallelism": round(self.parallelism, 4),
                "value": round(self.value, 4),
                "reasons": list(self.reasons)}


@dataclass
class PlanCandidate:
    plan: TaskPlan
    score: PlanScore
    source: str = "model"

    def as_dict(self) -> dict[str, Any]:
        return {"source": self.source, "score": self.score.as_dict(),
                "plan": self.plan.as_dict()}


class PlanCritic:
    """Deterministic scoring for plan candidates."""

    def __init__(self, *, max_nodes: int = 12,
                 world_model: Any | None = None):
        self.max_nodes = max(1, int(max_nodes))
        self.world_model = world_model

    def score(self, plan: TaskPlan, *, capabilities: Iterable[str] | None = None,
              value_model: Any | None = None) -> PlanScore:
        errors = plan.validate(capabilities=capabilities, max_nodes=self.max_nodes)
        if errors:
            return PlanScore(0.0, 0.0, 0.0, 0.0, 0.0,
                             tuple(errors[:4]))
        nodes = plan.nodes
        count = max(1, len(nodes))
        verified = sum(1 for node in nodes if node.verify)
        coverage = verified / count
        total_steps = sum(max(1, node.budget.max_steps) for node in nodes)
        total_seconds = sum(max(1.0, node.budget.max_seconds) for node in nodes)
        # Penalize plans that spend far more budget than a minimal plan.
        efficiency = 1.0 - min(1.0, (total_steps / (count * 16.0)) * 0.7
                               + (total_seconds / (count * 180.0)) * 0.3)
        independent = [node for node in nodes if not node.depends_on]
        parallel = len(independent) / count if independent else 0.0
        heuristic = (0.5 * coverage + 0.25 * efficiency
                     + 0.15 * parallel + 0.10)
        learned = 0.5
        if self.world_model is not None:
            try:
                learned = float(self.world_model.plan_prior(plan))
            except Exception:
                learned = 0.5
        elif value_model is not None:
            try:
                learned = float(value_model.predict(plan))
            except Exception:
                learned = 0.5
        # Start conservative (cold model is just a prior), then let observed
        # outcomes take over.  The interface is model-agnostic: a later learned
        # ranker can replace the logistic regression without touching search.
        weight = 0.3
        if value_model is not None:
            updates = int(getattr(value_model, "updates", 0) or 0)
            weight = min(0.6, 0.25 + 0.01 * min(updates, 35))
        total = (1.0 - weight) * heuristic + weight * learned
        reasons = [
            f"nodes={len(nodes)}",
            f"verify={verified}/{len(nodes)}",
            f"steps={total_steps}",
            f"independent={len(independent)}",
            f"value={learned:.3f}",
            f"value_weight={weight:.2f}",
        ]
        return PlanScore(total, 1.0, coverage, efficiency, parallel,
                         tuple(reasons), value=learned)


class PlanSearch:
    """Generate multiple candidates and choose the best valid one."""

    def __init__(self, planner: PlanPlanner | None = None,
                 critic: PlanCritic | None = None, *,
                 samples: int = 3, memory: Any | None = None,
                 value_model: Any | None = None,
                 world_model: Any | None = None):
        self.planner = planner or PlanPlanner()
        self.critic = critic or PlanCritic(
            max_nodes=self.planner.max_nodes, world_model=world_model)
        self.world_model = world_model
        self.samples = max(1, int(samples))
        self.memory = memory
        self.value_model = value_model
        self.last_error = ""

    def search(self, goal: str, *, provider: Any | None = None,
               tools: Iterable[Mapping[str, Any]] | None = None,
               context: Mapping[str, Any] | None = None) -> TaskPlan:
        names = capability_names(tools) if tools is not None else None
        context = dict(context or {})
        if self.memory is not None:
            try:
                insights = self.memory.insights(goal, capabilities=names, limit=3)
                if insights:
                    context["planning_insights"] = insights
            except Exception:
                pass
        if self.value_model is not None:
            try:
                hints = self.value_model.hints(limit=3)
                if hints:
                    context["value_hints"] = hints
            except Exception:
                pass
        candidates: list[PlanCandidate] = []
        if self.memory is not None:
            try:
                remembered = self.memory.template(goal, capabilities=names)
                if remembered is not None:
                    candidates.append(PlanCandidate(
                        remembered, self.critic.score(
                            remembered, capabilities=names,
                            value_model=self.value_model),
                        "memory"))
            except Exception:
                pass
        for index in range(self.samples):
            try:
                plan = self.planner.plan(
                    goal, provider=provider, tools=tools, context=context,
                    temperature=0.1 + 0.15 * index)
            except Exception:
                continue
            score = self.critic.score(
                plan, capabilities=names, value_model=self.value_model)
            candidates.append(PlanCandidate(plan, score, "model"))
        if not candidates:
            self.last_error = "planner produced no candidates"
            raise PlanUnavailable(self.last_error)
        unique: dict[str, PlanCandidate] = {}
        for candidate in candidates:
            if candidate.score.validity <= 0:
                continue
            key = _plan_key(candidate.plan)
            current = unique.get(key)
            if current is None or candidate.score.total > current.score.total:
                unique[key] = candidate
        if not unique:
            self.last_error = "all plan candidates failed validation"
            raise PlanUnavailable(self.last_error)
        selected = max(unique.values(), key=lambda item: item.score.total)
        plan = selected.plan.fresh_copy()
        plan.goal = goal
        return plan

    def rank(self, goal: str, *, provider: Any | None = None,
             tools: Iterable[Mapping[str, Any]] | None = None,
             context: Mapping[str, Any] | None = None) -> list[PlanCandidate]:
        names = capability_names(tools) if tools is not None else None
        plans = []
        for index in range(self.samples):
            plan = self.planner.plan(goal, provider=provider, tools=tools,
                                     context=context,
                                     temperature=0.1 + 0.15 * index)
            plans.append(PlanCandidate(
                plan.fresh_copy(),
                self.critic.score(plan, capabilities=names,
                                  value_model=self.value_model), "model"))
        return sorted(plans, key=lambda item: item.score.total, reverse=True)


def _plan_key(plan: TaskPlan) -> str:
    payload = {
        "deliverable": plan.deliverable,
        "nodes": [
            {"id": node.id, "kind": _value(node.kind),
             "capability": node.capability, "arguments": node.arguments,
             "depends_on": list(node.depends_on),
             "verify": [item.as_dict() for item in node.verify],
             "text_handoff": node.text_handoff.source_node if node.text_handoff else "",
             "resources": list(node.resources)}
            for node in plan.nodes
        ]
    }
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)


def _value(value: Any) -> str:
    return value.value if hasattr(value, "value") else str(value)
