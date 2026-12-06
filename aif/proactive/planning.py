"""Translate OODA decisions/actions into typed TaskPlans.

This module is platform-neutral: actions carry capability names, arguments and
optional resource/verification metadata.  Android/Linux snapshot verification
is still injected through the adapters at the composition root.
"""
from __future__ import annotations

import uuid
from typing import Any, Iterable, Mapping

from ..planning.models import Budget, NodeKind, PlanNode, Postcondition, TaskPlan


def plan_from_actions(goal: str, actions: Iterable[Mapping[str, Any]], *,
                      platform: str = "") -> TaskPlan:
    nodes: list[PlanNode] = []
    previous = ""
    for index, action in enumerate(actions):
        action = action if isinstance(action, Mapping) else {}
        capability = str(action.get("capability") or action.get("tool") or "")
        if not capability:
            continue
        node_id = f"n{index + 1}"
        app = str(action.get("app") or "")
        resources = action.get("resources")
        if not resources:
            resources = (f"app:{app}",) if app else ()
        verify = tuple(Postcondition.from_dict(item)
                       for item in action.get("verify") or [])
        item_platform = str(action.get("platform") or platform or "")
        nodes.append(PlanNode(
            id=node_id, kind=NodeKind.ACT,
            goal=str(action.get("goal") or action.get("label") or goal),
            capability=capability,
            arguments=dict(action.get("arguments") or {}),
            depends_on=(previous,) if previous else (),
            resources=tuple(str(item) for item in resources),
            budget=Budget.from_dict(action.get("budget")),
            verify=verify,
            max_attempts=max(1, int(action.get("max_attempts") or 1)),
            metadata={"platform": item_platform} if item_platform else {},
        ))
        previous = node_id
    return TaskPlan(plan_id="ooda_" + uuid.uuid4().hex[:12], goal=goal,
                    nodes=nodes, metadata={"planner": "ooda-actions"})


def plan_from_orchestration(goal: str, orchestration: Mapping[str, Any], *,
                            platform: str = "") -> TaskPlan | None:
    # Agent classifications are suggestions, not executable subtasks.
    actions = orchestration.get("actions")
    if not isinstance(actions, list) or not actions:
        return None
    if any(not isinstance(item, Mapping) or not item.get("app") or not item.get("goal")
           for item in actions):
        return None
    return plan_from_actions(goal, actions, platform=platform)
