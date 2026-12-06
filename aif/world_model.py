"""World-model facade shared by planning, simulation and recovery.

This is deliberately a composition layer: capability statistics, causal
summaries, semantic resolution and the value model remain separate models, but
planners/runtimes get one stable contract instead of importing each subsystem.
"""
from __future__ import annotations

from typing import Any, Iterable, Mapping


class WorldModel:
    def __init__(self, capability_learner: Any, *,
                 value_model: Any | None = None,
                 semantic_learner: Any | None = None):
        self.capability_learner = capability_learner
        self.value_model = value_model
        self.semantic_learner = semantic_learner

    def capability(self, name: str) -> dict[str, Any]:
        try:
            stats = self.capability_learner.stats(name)
        except Exception:
            stats = {"success_rate": 0.5, "samples": 0}
        return {"name": str(name), **stats}

    def predict_success(self, name: str) -> float:
        stats = self.capability(name)
        return max(0.0, min(1.0, float(stats.get("success_rate") or 0.5)))

    def plan_prior(self, plan: Any) -> float:
        nodes = list(getattr(plan, "nodes", ()) or ())
        capabilities = [node.capability for node in nodes if getattr(node, "capability", "")]
        if capabilities:
            observed = sum(self.predict_success(name)
                           for name in capabilities) / len(capabilities)
        else:
            observed = 0.5
        learned = 0.5
        if self.value_model is not None:
            try:
                learned = float(self.value_model.predict(plan))
            except Exception:
                learned = 0.5
        return 0.7 * observed + 0.3 * learned

    def causal_summary(self, name: str) -> dict[str, Any]:
        try:
            return self.capability_learner.scm_summary(name)
        except Exception:
            return {"name": name, "kernel": None, "continuous": {},
                    "discrete": {}}

    def discovery(self, *, method: str = "linear") -> dict[str, Any]:
        try:
            return self.capability_learner.discovery.discover(
                "", method=method, max_cond=1).as_dict()
        except Exception:
            return {"samples": 0, "variables": [], "edges": []}

    def snapshot(self) -> dict[str, Any]:
        try:
            capabilities = self.capability_learner.snapshot(50)
        except Exception:
            capabilities = []
        return {"capabilities": capabilities,
                "value_model": (self.value_model.snapshot()
                                if self.value_model is not None else None),
                "causal": self.discovery()}

    def as_dict(self) -> dict[str, Any]:
        return self.snapshot()
