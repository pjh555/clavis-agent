"""Closed-loop learning: outcome -> attribution -> value model -> policy hints."""
from __future__ import annotations

from typing import Any

from .attribution import Attribution, attribute_run
from .value import ValueModel


class LearningLoop:
    def __init__(self, events: Any, value: ValueModel):
        self.events = events
        self.value = value
        self.last: Attribution | None = None
        self.observations = 0

    def observe(self, plan: Any, run: Any) -> Attribution:
        attribution = attribute_run(run)
        update = self.value.observe(plan, run, attribution)
        self.last = attribution
        self.observations += 1
        if attribution.kind.value != "unknown" or attribution.node_id:
            self.events.append_agent_event(
                "failure.attributed",
                task_id=str(getattr(run.plan, "task_id", "") or ""),
                plan_id=str(getattr(run.plan, "plan_id", "") or ""),
                node_id=attribution.node_id,
                payload=attribution.as_dict(),
            )
        self.events.append_agent_event(
            "learning.updated",
            task_id=str(getattr(run.plan, "task_id", "") or ""),
            plan_id=str(getattr(run.plan, "plan_id", "") or ""),
            payload={
                "updates": update["updates"],
                "label": update["label"],
                "prediction": update["prediction"],
                "error": update["error"],
                "attribution": attribution.kind.value,
            },
        )
        return attribution

    def hints(self, *, limit: int = 3) -> list[str]:
        return self.value.hints(limit=limit)

    def snapshot(self) -> dict[str, Any]:
        return {
            "observations": self.observations,
            "value": self.value.snapshot(),
            "last_attribution": self.last.as_dict() if self.last else None,
        }
