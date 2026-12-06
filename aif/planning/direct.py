"""Execute legacy ``ActionPlan`` objects through the typed ``PlanRuntime``.

``ActionPlanRuntime`` once owned a second execution loop with its own retry,
approval, verification and recovery semantics.  This module projects an
ActionPlan onto a TaskPlan and lets PlanRuntime schedule the nodes while
keeping the legacy hooks (observer, verifier, ledger, operation receipts)
at the node boundary.
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping

from ..protocol import ActionPlan, ActionStep, RiskLevel, StepStatus
from .action_adapter import action_plan_to_task_plan, sync_action_plan
from .models import NodeStatus, PlanStatus
from .runtime import NodeContext, NodeResult, PlanRun, PlanRuntime


@dataclass
class DirectOutcome:
    run: PlanRun
    results: dict[str, Any] = field(default_factory=dict)
    waiting_step: ActionStep | None = None
    paused_step: ActionStep | None = None
    uncertain_step: ActionStep | None = None

    def failed(self) -> bool:
        return any(node.status in (NodeStatus.FAILED, NodeStatus.SKIPPED)
                   for node in self.run.plan.nodes)


def _step_output(step: ActionStep) -> Any:
    value = step.result
    if isinstance(value, Mapping):
        return value.get("output")
    return value


def _journaled(step: ActionStep) -> bool:
    marker = step.result.get("execution") if isinstance(step.result, Mapping) else None
    return isinstance(marker, Mapping) and marker.get("journaled") is True


def execute_action_plan(
        task: Any, plan: ActionPlan, registry: Any, *,
        store: Any = None,
        confirmed: bool = False, approval: Mapping[str, Any] | None = None,
        recovering: bool = False, retry_uncertain: bool = False,
        observer: Callable[[], dict] | None = None,
        verifier: Callable[[ActionStep, Any, dict], bool] | None = None,
        retries: int = 1, ledger: Any | None = None,
        stop_on_error: bool = True,
        authorize_factory: Callable[[ActionStep, dict], Callable[[], bool] | None]
        | None = None,
        flow: Any | None = None, taint: Any | None = None) -> DirectOutcome:
    from ..capability import _resolve_step_arguments
    from .action_runtime import ActionPlanRuntime

    typed = action_plan_to_task_plan(
        plan, goal=str(getattr(task, "goal", "")),
        task_id=str(getattr(task, "task_id", "")),
        node_prefix="step", sequential=False, with_state=True)
    steps = {step.step_id: step for step in plan.steps}
    if recovering:
        for node in typed.nodes:
            step = steps.get(node.id)
            if step is not None and step.status is StepStatus.RUNNING:
                # PlanRuntime refuses to schedule a node that is already
                # RUNNING.  Recovery first has to inspect its receipt, so
                # expose the prior state as metadata and schedule it.
                node.metadata["recovering_running"] = True
                node.status = NodeStatus.PENDING
    records: dict[str, Any] = {}
    results: dict[str, Any] = {}
    failed = False

    approved_step_id = ""
    if isinstance(approval, Mapping):
        approved_step_id = str(
            (approval.get("binding") or {}).get("step_id") or "")
    approve_all = bool(confirmed)
    effective_retry = bool(retry_uncertain and not recovering)
    for node in typed.nodes:
        step = steps.get(node.id)
        if node.status is NodeStatus.DONE and step is not None:
            results[node.id] = node.result
            records[node.id] = step.result

    def dispatch(node: Any, context: NodeContext) -> NodeResult:
        nonlocal approved_step_id, approve_all, failed, effective_retry
        step = steps.get(node.id)
        if step is None:
            return NodeResult(False, error=f"unknown step {node.id}")
        if node.status is NodeStatus.DONE:
            records[node.id] = step.result
            return NodeResult(True, output=node.result)
        if recovering and node.status in (NodeStatus.FAILED, NodeStatus.SKIPPED):
            failed = True
            return NodeResult(False, error=node.error or "操作未完成")
        if store is not None and store.task_status(task.task_id) != "running":
            context.cancel.set()
            return NodeResult(False, meta={"not_started": True})
        arguments = _resolve_step_arguments(dict(node.arguments), results)
        recovered = None
        if recovering and node.metadata.get("recovering_running") is True:
            record, conflict = ActionPlanRuntime.step_receipt(
                task, step, arguments, registry)
            if conflict or (record is not None
                            and record.status in ("running", "uncertain")):
                return NodeResult(False, meta={
                    "paused": True, "pause_reason":
                    "任务在执行期间中断，外部结果需要核验",
                    "recovery": {"kind": "reconciliation_required",
                                 "step_id": node.id}})
            if record is not None and record.status in ("done", "failed"):
                recovered = ActionPlanRuntime.receipt_result(record, step)
            else:
                capability = registry.get(node.capability)
                if not (_journaled(step)
                        and registry.operations is not None
                        and capability is not None
                        and capability.side_effect):
                    return NodeResult(False, meta={
                        "paused": True, "pause_reason":
                        "任务在执行期间中断，外部结果需要核验",
                        "recovery": {"kind": "reconciliation_required",
                                     "step_id": node.id}})
        approved_step = approved_step_id == node.id
        approved = approved_step or approve_all
        requires_confirmation = bool(
            node.metadata.get("requires_confirmation"))
        if requires_confirmation and not approved and recovered is None:
            proof_step = ActionStep(
                step_id=node.id, label=node.goal,
                capability=node.capability, arguments=arguments,
                risk=RiskLevel(str(node.metadata.get("risk") or "low")),
                requires_confirmation=True)
            return NodeResult(False, meta={
                "requires_confirmation": True,
                "approval_step": proof_step.to_dict()})
        if recovered is None:
            step.status = StepStatus.RUNNING
            step.started_at = time.strftime("%Y-%m-%dT%H:%M:%S")
            step.attempts += 1
            capability = registry.get(node.capability)
            step.result = {"execution": {"journaled": bool(
                registry.operations is not None and capability
                and capability.side_effect)}}
            if store is not None and not store.save_step(
                    task.task_id, step, only_running=True):
                context.cancel.set()
                return NodeResult(False, meta={"not_started": True})
            authorize = (authorize_factory(step, arguments)
                         if approved_step and authorize_factory is not None
                         else None)
            result = registry.execute(
                node.capability, arguments,
                session_id=str(getattr(task, "session_id", "")),
                confirmed=approved,
                task_id=str(getattr(task, "task_id", "")),
                operation_id=f"task:{task.task_id}:{node.id}",
                retry_uncertain=effective_retry,
                authorize=authorize,
                flow=flow, taint=taint)
        else:
            result = recovered
        if approved_step:
            approved_step_id = ""
        approve_all = False
        effective_retry = False
        if observer is not None and verifier is not None and result.ok:
            for _ in range(max(0, int(retries)) + 1):
                observation = observer() or {}
                result.meta["observation"] = observation
                if verifier(step, result, observation):
                    break
            else:
                result.ok = False
                result.error = "操作结果未通过验证"
        step.result = result.to_dict()
        records[node.id] = step.result
        step.finished_at = time.strftime("%Y-%m-%dT%H:%M:%S")
        if result.ok:
            step.status = StepStatus.SUCCEEDED
            step.error = ""
            results[node.id] = result.output
            if ledger is not None and result.meta.get("observation"):
                ledger.checkpoint(task.task_id, step.step_id, result.output,
                                  evidence=result.meta["observation"])
            if store is not None:
                store.save_step(task.task_id, step)
            return NodeResult(True, output=result.output)
        step.status = StepStatus.FAILED
        step.error = result.error
        if ledger is not None:
            ledger.fail(task.task_id, step.step_id,
                        {"error": result.error,
                         "observation": result.meta.get("observation") or {}})
        if store is not None:
            store.save_step(task.task_id, step)
        if result.requires_confirmation:
            return NodeResult(False, meta={
                "requires_confirmation": True,
                "approval_step": step.to_dict()})
        failed = True
        if stop_on_error:
            context.cancel.set()
        if result.meta.get("uncertain"):
            return NodeResult(False, error=result.error,
                              meta={"uncertain": True})
        return NodeResult(False, error=result.error)

    runtime = PlanRuntime(max_workers=1)
    run = runtime.run(typed, dispatch)
    if stop_on_error and failed:
        # A failure is terminal for the legacy controller.  PlanRuntime
        # cancels pending nodes when the dispatch asks it to stop; restore
        # those nodes so persisted state matches the legacy contract.
        for node in run.plan.nodes:
            if node.status is NodeStatus.CANCELLED and not node.started_at:
                node.status = NodeStatus.PENDING
                node.error = ""
        if run.status is PlanStatus.CANCELLED:
            run.status = PlanStatus.FAILED
    sync_action_plan(plan, run.plan)
    for step_id, record in records.items():
        if step_id in steps:
            steps[step_id].result = record
    outcome = DirectOutcome(run=run, results=results)
    for node in run.plan.nodes:
        step = steps.get(node.id)
        if step is None:
            continue
        if node.status is NodeStatus.WAITING_APPROVAL:
            outcome.waiting_step = step
        elif node.status is NodeStatus.PAUSED:
            outcome.paused_step = step
        elif node.status is NodeStatus.UNCERTAIN:
            outcome.uncertain_step = step
    return outcome
