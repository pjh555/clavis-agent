"""Compatibility bridge between the legacy ActionPlan and typed TaskPlan.

ActionPlan remains the wire/UI shape; TaskPlan is the canonical execution
graph.  These functions make the conversion explicit instead of duplicating
mapping logic in the turn compiler and the cognitive engine.
"""
from __future__ import annotations

from typing import Any, Iterable, Mapping

from ..protocol import ActionPlan, ActionStep, RiskLevel, StepStatus
from ..resources import capability_resources
from .models import Budget, NodeKind, NodeStatus, PlanNode, TaskPlan

_STATUS_TO_STEP = {
    NodeStatus.DONE: StepStatus.SUCCEEDED,
    NodeStatus.FAILED: StepStatus.FAILED,
    NodeStatus.SKIPPED: StepStatus.SKIPPED,
    NodeStatus.CANCELLED: StepStatus.CANCELLED,
    NodeStatus.PENDING: StepStatus.PENDING,
    NodeStatus.READY: StepStatus.PENDING,
    NodeStatus.RUNNING: StepStatus.RUNNING,
    NodeStatus.UNCERTAIN: StepStatus.RUNNING,
    NodeStatus.WAITING_APPROVAL: StepStatus.PENDING,
    NodeStatus.PAUSED: StepStatus.PENDING,
}

_STEP_TO_NODE = {
    StepStatus.SUCCEEDED: NodeStatus.DONE,
    StepStatus.FAILED: NodeStatus.FAILED,
    StepStatus.SKIPPED: NodeStatus.SKIPPED,
    StepStatus.CANCELLED: NodeStatus.CANCELLED,
    StepStatus.PENDING: NodeStatus.PENDING,
    StepStatus.RUNNING: NodeStatus.RUNNING,
}


def action_plan_to_task_plan(action_plan: ActionPlan, *, goal: str = "",
                             task_id: str = "", node_prefix: str = "n",
                             sequential: bool = True,
                             max_steps: int = 12,
                             max_seconds: float = 300.0,
                             with_state: bool = False) -> TaskPlan:
    nodes: list[PlanNode] = []
    previous = ""
    for index, step in enumerate(action_plan.steps or ()):
        node_id = (f"{node_prefix}{index + 1}" if node_prefix == "n"
                   else str(step.step_id or f"{node_prefix}{index + 1}"))
        depends = ((previous,) if sequential and previous
                   else tuple(str(item) for item in step.depends_on or ()))
        risk = getattr(step, "risk", None)
        status = (_STEP_TO_NODE.get(getattr(step, "status", None),
                                    NodeStatus.PENDING) if with_state
                  else NodeStatus.PENDING)
        result = (step.result.get("output")
                  if with_state and isinstance(step.result, Mapping)
                  else (step.result if with_state else None))
        nodes.append(PlanNode(
            id=node_id,
            goal=str(step.label or goal or step.capability or ""),
            kind=NodeKind.ACT,
            capability=str(step.capability or ""),
            arguments=dict(step.arguments or {}),
            depends_on=depends,
            resources=(f"action:{index + 1}",) if node_prefix == "n"
            else capability_resources(str(step.capability or "")),
            budget=Budget(max_steps=max_steps, max_seconds=max_seconds),
            status=status,
            result=result,
            error=str(getattr(step, "error", "") or "") if with_state else "",
            attempts=int(getattr(step, "attempts", 0) or 0) if with_state else 0,
            metadata={
                "risk": getattr(risk, "value", str(risk or "low")),
                "requires_confirmation": bool(
                    getattr(step, "requires_confirmation", False)),
            },
        ))
        previous = node_id
    return TaskPlan(
        plan_id=str(action_plan.plan_id or ""),
        task_id=str(task_id or action_plan.task_id or ""),
        goal=str(goal or action_plan.goal or ""),
        nodes=nodes,
        metadata={"planner": "action-adapter", "shape": "direct",
                  "action_plan": action_plan.to_dict()
                  if hasattr(action_plan, "to_dict") else {}},
    )


def task_plan_to_action_plan(task_plan: TaskPlan, *,
                             task_id: str = "") -> ActionPlan:
    steps = []
    for node in task_plan.nodes:
        if not node.capability:
            continue
        steps.append(ActionStep(
            step_id=node.id,
            label=node.goal,
            capability=node.capability,
            arguments=dict(node.arguments),
            depends_on=list(node.depends_on),
            risk=RiskLevel(str(node.metadata.get("risk") or "low")),
            requires_confirmation=bool(
                node.metadata.get("requires_confirmation", False)),
            status=_STATUS_TO_STEP.get(node.status, StepStatus.PENDING),
            result=node.result,
            error=node.error,
            attempts=node.attempts,
            started_at=str(node.started_at or ""),
            finished_at=str(node.finished_at or ""),
        ))
    return ActionPlan(
        plan_id=task_plan.plan_id, task_id=str(task_id or task_plan.task_id or ""),
        goal=task_plan.goal, steps=steps,
        direct=str(task_plan.metadata.get("shape") or "") == "direct",
        meta=dict(task_plan.metadata))


def sync_action_plan(action_plan: ActionPlan, task_plan: TaskPlan) -> None:
    """Project final TaskPlan node state back onto the legacy ActionPlan."""
    by_id = {step.step_id: step for step in action_plan.steps}
    for node in task_plan.nodes:
        step = by_id.get(node.id)
        if step is None and node.capability:
            step = ActionStep(
                step_id=node.id, capability=node.capability,
                arguments=dict(node.arguments),
                risk=RiskLevel(str(node.metadata.get("risk") or "low")))
            action_plan.steps.append(step)
            by_id[node.id] = step
        if step is None:
            continue
        step.status = _STATUS_TO_STEP.get(node.status, StepStatus.PENDING)
        step.result = node.result
        step.error = node.error
        step.attempts = node.attempts
        step.started_at = str(node.started_at or "")
        step.finished_at = str(node.finished_at or "")


def apply_action_status(task_plan: TaskPlan, action_plan: ActionPlan) -> TaskPlan:
    by_step = {step.step_id: step for step in action_plan.steps}
    for node in task_plan.nodes:
        step = by_step.get(node.id)
        if step is not None:
            node.status = _STEP_TO_NODE.get(step.status, NodeStatus.PENDING)
            node.result = step.result
            node.error = step.error
            node.attempts = step.attempts
    return task_plan
