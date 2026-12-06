"""Dependency-ordered multi-agent execution semantics.

This module is the legacy ``Subtask`` API.  Execution is delegated to the
typed :mod:`aif.planning` runtime so dependencies, resources, retries and
checkpoints use the same machinery as the rest of the Agent.

Nodes with the same ``app`` share a resource key and therefore serialize;
independent apps may run in parallel.
"""
from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Mapping

from ..planning.models import Budget, NodeKind, NodeStatus, PlanNode, TaskPlan
from ..planning.runtime import NodeContext, NodeResult, PlanRuntime


@dataclass
class Subtask:
    id: str
    app: str
    goal: str
    depends_on: tuple[str, ...] = ()
    status: str = "pending"       # pending | running | done | failed | skipped
    attempts: int = 0
    result: dict[str, Any] = field(default_factory=dict)
    evidence: dict[str, Any] = field(default_factory=dict)
    error: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {"id": self.id, "app": self.app, "goal": self.goal,
                "depends_on": list(self.depends_on), "status": self.status,
                "attempts": self.attempts, "result": dict(self.result),
                "evidence": dict(self.evidence), "error": self.error}


@dataclass(frozen=True)
class DagResult:
    ok: bool
    tasks: tuple[dict, ...]
    latency_ms: int
    error: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {"ok": self.ok, "tasks": list(self.tasks),
                "latency_ms": self.latency_ms, "error": self.error}


class SubtaskGraph:
    def __init__(self, tasks: Iterable[Subtask], *, max_attempts: int = 1,
                 timeout_seconds: float = 120.0, max_workers: int = 4):
        self.tasks = list(tasks)
        self.max_attempts = max(1, int(max_attempts))
        self.timeout_seconds = float(timeout_seconds)
        self.max_workers = max(1, int(max_workers))

    def run(self, execute: Callable[[Subtask], Mapping[str, Any]]) -> DagResult:
        started = time.monotonic()
        if not self.tasks:
            return DagResult(True, (), 0)
        by_id = {task.id: task for task in self.tasks}
        if len(by_id) != len(self.tasks):
            return DagResult(False, (), 0, "duplicate subtask id")
        plan = TaskPlan(
            plan_id="subtasks_" + uuid.uuid4().hex[:12],
            goal="",
            nodes=[self._node(task) for task in self.tasks],
        )
        errors = plan.validate(max_nodes=max(1, len(self.tasks)))
        if errors:
            for task in self.tasks:
                task.status = "skipped"
                task.error = "; ".join(errors)
            return DagResult(False, tuple(task.as_dict() for task in self.tasks),
                             int((time.monotonic() - started) * 1000),
                             "; ".join(errors))

        def runner(node: PlanNode, context: NodeContext) -> NodeResult:
            task = by_id[node.id]
            task.status = "running"
            task.attempts = node.attempts
            try:
                result = dict(execute(task) or {})
            except Exception as error:
                result = {"ok": False, "error": str(error)}
            evidence = result.pop("evidence", None)
            if isinstance(evidence, Mapping):
                result.setdefault("meta", {})["evidence"] = dict(evidence)
            if not result.get("ok", "error" not in result):
                result["retryable"] = True
            return NodeResult.from_mapping(result)

        run = PlanRuntime(max_workers=self.max_workers).run(plan, runner)
        for node in plan.nodes:
            task = by_id[node.id]
            task.attempts = node.attempts
            task.error = node.error
            task.status = _status(node.status)
            task.result = (dict(node.result) if isinstance(node.result, Mapping)
                           else {"output": node.result})
            if node.metadata.get("evidence") and isinstance(
                    node.metadata["evidence"], Mapping):
                task.evidence = dict(node.metadata["evidence"])
        failed = [task for task in self.tasks
                  if task.status in ("failed", "skipped")]
        return DagResult(
            ok=not failed and run.status.value == "succeeded",
            tasks=tuple(task.as_dict() for task in self.tasks),
            latency_ms=int((time.monotonic() - started) * 1000),
            error=(failed[0].error if failed else run.error),
        )

    def _node(self, task: Subtask) -> PlanNode:
        return PlanNode(
            id=task.id,
            goal=task.goal,
            kind=NodeKind.ACT,
            capability="subtask",
            depends_on=tuple(task.depends_on),
            resources=(f"app:{task.app}",) if task.app else (),
            budget=Budget(max_steps=self.max_attempts,
                          max_seconds=self.timeout_seconds),
            max_attempts=self.max_attempts,
            metadata={"app": task.app},
        )


def _status(value: NodeStatus) -> str:
    if value is NodeStatus.DONE:
        return "done"
    if value is NodeStatus.FAILED:
        return "failed"
    if value in (NodeStatus.SKIPPED, NodeStatus.CANCELLED, NodeStatus.UNCERTAIN):
        return "skipped"
    if value is NodeStatus.RUNNING:
        return "running"
    return "pending"
