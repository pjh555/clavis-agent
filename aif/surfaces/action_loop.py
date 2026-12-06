"""Observe → execute → verify loop (UFO AppAgent-style, lightweight).

A single tool call is not an action plan.  This module drives a small sequence
of steps and reads the world again when the expected effect is missing.
It has no dependency on the terminal adapter: ``execute``
and ``observe`` are injected, so it is deterministic in tests.
"""
from __future__ import annotations

import inspect
import json
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable


@dataclass
class Step:
    tool: str
    args: dict[str, Any] = field(default_factory=dict)
    verify: str = ""  # substring expected in result/observation, empty = just ok
    label: str = ""
    operation_id: str = ""


@dataclass
class StepOutcome:
    label: str
    tool: str
    result: dict
    observation: dict
    verified: bool
    attempts: int


def _text(value: Any) -> str:
    if isinstance(value, str):
        return value
    try:
        return json.dumps(value, ensure_ascii=False)
    except (TypeError, ValueError):
        return str(value)


def _verified(step: Step, result: dict, observation: dict | None) -> bool:
    if result.get("ok") is not True:
        return False
    if not step.verify:
        return True
    expected = step.verify.casefold()
    evidence = result if observation is None else observation
    return expected in _text(evidence).casefold()


def _execute_step(execute: Callable[..., dict], step: Step) -> dict:
    """Pass the durable operation id only to callables that accept it."""
    if step.operation_id:
        try:
            parameters = inspect.signature(execute).parameters
        except (TypeError, ValueError):
            parameters = {}
        accepts = ("operation_id" in parameters or any(
            item.kind is inspect.Parameter.VAR_KEYWORD
            for item in parameters.values()))
        if accepts:
            return execute(step.tool, dict(step.args),
                           operation_id=step.operation_id) or {}
    return execute(step.tool, dict(step.args)) or {}


def run(steps: list[Step], *, execute: Callable[[str, dict], dict],
        observe: Callable[[], dict] | None = None,
        retries: int = 1, on_step: Callable[[Step, dict], None] | None = None) -> dict:
    """Execute steps as one typed plan through the shared PlanRuntime.

    The former bespoke loop is gone.  Each Step becomes an ACT node; a failed
    node blocks downstream nodes through the normal DAG scheduler.  Observation
    retries happen inside the node action, not in a second execution engine.
    """
    from ..planning import Budget, NodeKind, PlanNode, PlanNodeExecutor, PlanRuntime, TaskPlan
    from ..planning.runtime import NodeResult

    if not steps:
        return {"ok": False, "verified": False, "steps": []}
    nodes = []
    by_id: dict[str, Step] = {}
    outcomes: dict[str, StepOutcome] = {}
    previous = ""
    for index, step in enumerate(steps):
        node_id = f"s{index + 1}"
        by_id[node_id] = step
        nodes.append(PlanNode(
            id=node_id, goal=step.label or step.tool, kind=NodeKind.ACT,
            capability=step.tool, arguments=dict(step.args),
            depends_on=(previous,) if previous else (),
            resources=(f"step:{index + 1}",),
            budget=Budget(max_steps=1, max_seconds=120),
        ))
        previous = node_id
    plan = TaskPlan(
        plan_id="action_loop_" + uuid.uuid4().hex[:16],
        goal="action loop", nodes=nodes)

    def act(node, context):
        step = by_id[node.id]
        try:
            result = _execute_step(execute, step)
        except Exception as error:
            result = {"ok": False, "error": str(error)}
        observation = None
        verified = _verified(step, result, None)
        if observe and result.get("ok") is True:
            for _ in range(max(0, int(retries)) + 1):
                observation = observe() or {}
                verified = _verified(step, result, observation)
                if verified:
                    break
        outcome = StepOutcome(
            label=step.label or step.tool, tool=step.tool, result=result,
            observation=observation or {}, verified=verified, attempts=1)
        outcomes[node.id] = outcome
        if on_step:
            on_step(step, {"verified": verified, "result": result})
        return NodeResult(ok=verified, output=result,
                          meta={"observation": observation or {},
                                "step": step.label or step.tool})

    executor = PlanNodeExecutor(act)
    plan_run = PlanRuntime(max_workers=1).run(plan, executor)
    ordered = [outcomes[node.id] for node in plan.nodes if node.id in outcomes]
    verified_all = bool(ordered) and all(item.verified for item in ordered)
    return {
        "ok": verified_all and plan_run.status.value == "succeeded",
        "verified": verified_all,
        "steps": [{
            "label": item.label, "tool": item.tool, "verified": item.verified,
            "attempts": item.attempts, "result": item.result,
        } for item in ordered],
    }
