"""SUBPLAN execution: run a nested TaskPlan with the same scheduler."""
from __future__ import annotations

from typing import Any

from .models import Evidence, NodeKind, PlanNode, PlanStatus, TaskPlan
from .runtime import Executor, NodeContext, NodeResult, PlanRuntime


class SubplanExecutor:
    """Wrap an inner executor and expand SUBPLAN nodes into nested plans.

    The nested plan inherits the parent cancellation token and returns its
    evidence and status as the node result.  This keeps Host/App subplans in
    the core framework without importing Android, Linux or terminal code.
    """

    def __init__(self, inner: Executor, *, runtime: PlanRuntime | None = None):
        self.inner = inner
        self.runtime = runtime or PlanRuntime()

    def __call__(self, node: PlanNode, context: NodeContext) -> NodeResult:
        if node.kind is not NodeKind.SUBPLAN:
            return self.inner(node, context)
        raw = node.metadata.get("plan") or node.arguments.get("plan")
        if not isinstance(raw, dict):
            return NodeResult(False, error=f"{node.id}: SUBPLAN has no plan payload")
        plan = TaskPlan.from_dict(raw)
        plan.plan_id = f"{context.run.plan.plan_id}:{node.id}"
        if not plan.goal:
            plan.goal = node.goal
        run = self.runtime.run(plan, self.inner, cancellation=context.cancel)
        evidence: list[Evidence] = []
        for child in run.plan.nodes:
            evidence.extend(child.evidence)
        return NodeResult(
            ok=run.status is PlanStatus.SUCCEEDED,
            output=run.as_dict(),
            evidence=evidence,
            error=run.error,
            retryable=False,
            meta={"subplan_id": plan.plan_id, "status": run.status.value,
                  "nodes": len(plan.nodes)},
        )
