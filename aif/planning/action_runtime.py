"""Lifecycle controller for legacy ActionPlan compatibility.

ActionPlan is a wire/UI projection.  Execution is always performed from a
TaskPlan through PlanRuntime; this controller owns the approval proof,
receipt recovery and task-state projection around that execution.
"""
from __future__ import annotations

import time
from typing import Any, Callable, Iterable, Mapping

from ..approval import TaskApprovals
from ..events import EventStore
from ..protocol import (
    ActionPlan, ActionStep, RiskLevel, StepStatus, Task, TaskStatus, new_id,
)
from ..trace import current_trace
from .action_adapter import action_plan_to_task_plan, apply_action_status
from .direct import execute_action_plan


class ActionPlanRuntime:
    def __init__(self, store: EventStore, registry: Any, *,
                 approvals: TaskApprovals | None = None, traces: Any = None,
                 unit_of_work: Any | None = None):
        self.store = store
        self.registry = registry
        self.approvals = approvals or TaskApprovals()
        self.traces = traces
        self.unit_of_work = unit_of_work

    # -- state helpers ---------------------------------------------------
    def _create_task(self, task: Task, *, replace: bool = True) -> None:
        if self.unit_of_work is not None:
            self.unit_of_work.create_task(task, replace=replace)
        else:
            self.store.create_task(task, replace=replace)

    def _update_task(self, task_id: str, **values: Any) -> bool:
        if self.unit_of_work is not None:
            return self.unit_of_work.update_task(task_id, **values)
        return self.store.update_task(task_id, **values)

    def _save_step(self, task_id: str, step: ActionStep, *,
                   only_running: bool = False) -> bool:
        if self.unit_of_work is not None:
            return self.unit_of_work.save_step(task_id, step,
                                               only_running=only_running)
        return self.store.save_step(task_id, step, only_running=only_running)

    def execute_plan(self, task: Task, plan: ActionPlan, *, confirmed: bool = False,
                     stop_on_error: bool = True,
                     observer: Callable[[], dict] | None = None,
                     verifier: Callable[[ActionStep, ExecutionResult, dict], bool] | None = None,
                     retries: int = 1, ledger: Any | None = None,
                     retry_uncertain: bool = False,
                     registry: Any | None = None,
                     flow: Any | None = None,
                     taint: Any | None = None) -> Task:
        task.plan = plan
        canonical = action_plan_to_task_plan(
            plan, goal=task.goal, task_id=task.task_id,
            node_prefix="step", sequential=False)
        task.meta["task_plan"] = canonical.as_dict()
        with self.store.task_owner(task.task_id) as owned:
            if not owned:
                return self._read_task(self.store.get_task(task.task_id))
            if self.unit_of_work is not None:
                started = self.unit_of_work.start_task(
                    task, status=TaskStatus.RUNNING, plan=plan,
                    meta={"execution_mode": "direct",
                          "replayable_plan": stop_on_error and verifier is None and ledger is None})
            else:
                self._create_task(task, replace=False)
                started = self._update_task(
                    task.task_id, status=TaskStatus.RUNNING, plan=plan,
                    meta={"execution_mode": "direct",
                          "replayable_plan": stop_on_error and verifier is None and ledger is None},
                    from_statuses=(TaskStatus.CREATED, TaskStatus.PLANNING))
            if not started:
                return self._read_task(self.store.get_task(task.task_id))
            return self._execute_claimed(
                task, plan, confirmed=confirmed, stop_on_error=stop_on_error,
                observer=observer, verifier=verifier, retries=retries,
                ledger=ledger, retry_uncertain=retry_uncertain,
                registry=registry, flow=flow, taint=taint)

    def finish(self, task: Task, *, meta: Mapping[str, Any] | None = None) -> Task:
        if (task.plan is not None and task.plan.steps
                and task.meta.get("execution_mode") != "plan"):
            canonical = action_plan_to_task_plan(
                task.plan, goal=task.goal, task_id=task.task_id,
                node_prefix="step", sequential=False)
            apply_action_status(canonical, task.plan)
            meta = {**dict(meta or {}), "task_plan": canonical.as_dict()}
        if meta is not None:
            task.meta.update(dict(meta))
        if self.unit_of_work is not None:
            if self.unit_of_work.finalize_task(task):
                return task
            return self._read_task(self.store.get_task(task.task_id))
        if self._update_task(task.task_id, status=task.status, plan=task.plan,
                             result=task.result, error=task.error, meta=meta,
                             from_statuses=(TaskStatus.RUNNING,)):
            if meta is not None:
                task.meta.update(dict(meta))
            return task
        return self._read_task(self.store.get_task(task.task_id))

    def _execute_claimed(self, task: Task, plan: ActionPlan, *,
                         confirmed: bool = False, stop_on_error: bool = True,
                         observer=None, verifier=None, retries: int = 1,
                         ledger=None, retry_uncertain: bool = False,
                         registry: Any | None = None,
                         recovering: bool = False,
                         approval: Mapping | None = None,
                         flow: Any | None = None,
                         taint: Any | None = None) -> Task:
        registry = registry or self.registry
        authorize = None
        if approval is not None:
            authorize = lambda step, arguments: self.approval_guard(
                approval, task, step, arguments)
        outcome = execute_action_plan(
            task, plan, registry, store=self.store,
            confirmed=confirmed, approval=approval, recovering=recovering,
            retry_uncertain=retry_uncertain, observer=observer,
            verifier=verifier, retries=retries, ledger=ledger,
            stop_on_error=stop_on_error, authorize_factory=authorize,
            flow=flow, taint=taint)
        if outcome.waiting_step is not None:
            task.result = outcome.results
            arguments = _resolve_step_arguments(
                outcome.waiting_step.arguments, outcome.results)
            return self.wait_for_approval(task, outcome.waiting_step, arguments)
        if outcome.paused_step is not None or outcome.uncertain_step is not None:
            task.result = outcome.results
            return self.require_reconciliation(
                task, outcome.paused_step or outcome.uncertain_step)
        task.result = outcome.results
        if outcome.failed():
            task.status = TaskStatus.FAILED
            task.error = outcome.run.error or next(
                (node.error for node in outcome.run.plan.nodes
                 if node.status.value in ("failed", "skipped")), "任务执行失败")
        elif outcome.run.status.value == "succeeded":
            task.status = TaskStatus.SUCCEEDED
            task.error = ""
        elif outcome.run.status.value == "cancelled":
            task.status = TaskStatus.CANCELLED
            task.error = outcome.run.error or "用户取消"
        else:
            task.status = TaskStatus.FAILED
            task.error = outcome.run.error or "任务执行失败"
        task.meta.pop("recovery", None)
        return self.finish(task, meta={"execution_engine": "plan_runtime",
                                       "recovery": None})

    # -- approval / reconciliation --------------------------------------
    def wait_for_approval(self, task: Task, step: ActionStep, arguments: dict, *,
                          pending_call: dict | None = None) -> Task:
        proof = self.approvals.issue(task, step, arguments)
        task.status = TaskStatus.WAITING_CONFIRMATION if proof else TaskStatus.FAILED
        task.error = "需要用户确认" if proof else "无法确定操作目标，请重新发起任务"
        step.status = StepStatus.PENDING if proof else StepStatus.FAILED
        step.error = task.error
        meta = {"approval": proof, "pending_call": pending_call, "recovery": None}
        task.meta.update(meta)
        if self.unit_of_work is not None and proof is not None and pending_call is None:
            if self.unit_of_work.save_approval(task, step, proof, error=task.error):
                self._trace_approval(task, step, proof)
                return task
        self._save_step(task.task_id, step, only_running=True)
        self._trace_approval(task, step, proof)
        return self.finish(task, meta=meta)

    def _grant_tool(self, capability: str) -> None:
        policy = getattr(self.registry, "policy", None)
        grant = getattr(policy, "grant_tool", None)
        if callable(grant):
            grant(str(capability))

    def _trace_approval(self, task: Task, step: ActionStep,
                        proof: Mapping | None) -> None:
        if self.traces is None or proof is None:
            return
        try:
            self.traces.record(
                current_trace(), "span_" + new_id("approval"),
                kind="approval", name=step.capability, status="waiting",
                attrs={"task_id": task.task_id, "step_id": step.step_id,
                       "approval_id": str(proof.get("id") or "")})
        except Exception:
            # Trace export is observational; the approval is already durable.
            return

    def approval_guard(self, approval: Mapping, task: Task, step: ActionStep,
                       arguments: dict) -> Callable[[], bool]:
        return lambda: self.approvals.verify(approval, task, step, arguments)

    def require_reconciliation(self, task: Task, step: ActionStep | None = None) -> Task:
        task.status = TaskStatus.PAUSED
        task.error = "任务在执行期间中断，外部结果需要核验"
        recovery = {"kind": "reconciliation_required",
                    "step_id": step.step_id if step is not None else ""}
        task.meta["recovery"] = recovery
        if self.unit_of_work is not None:
            if self.unit_of_work.save_reconciliation(task, step):
                return task
        return self.finish(task, meta={"recovery": recovery})

    @staticmethod
    def approval_step(task: Task, proof: Mapping) -> tuple[ActionStep | None, dict]:
        results = {}
        for step in task.plan.steps:
            if step.step_id == (proof.get("binding") or {}).get("step_id"):
                return step, _resolve_step_arguments(step.arguments, results)
            if step.status is StepStatus.SUCCEEDED:
                results[step.step_id] = (step.result.get("output")
                                         if isinstance(step.result, Mapping)
                                         else step.result)
        return None, {}

    @staticmethod
    def step_receipt(task: Task, step: ActionStep, arguments: dict, registry: Any):
        journal = registry.operations
        if journal is None:
            return None, False
        operation = journal.get(f"task:{task.task_id}:{step.step_id}")
        conflict = operation is not None and (
            operation.meta.get("task_id") != task.task_id
            or operation.meta.get("session_id") != task.session_id
            or operation.meta.get("capability") != step.capability
            or operation.arguments_hash != journal.arguments_hash(arguments))
        return operation, conflict

    @staticmethod
    def receipt_result(record, step: ActionStep) -> Any:
        from ..capability import ExecutionResult
        return ExecutionResult(
            record.status == "done", record.output, record.error,
            step.capability, cached=True,
            meta={"operation_id": record.operation_id, "recovered": True})

    @staticmethod
    def was_journaled(step: ActionStep) -> bool:
        marker = step.result.get("execution") if isinstance(step.result, Mapping) else None
        return isinstance(marker, Mapping) and marker.get("journaled") is True

    # -- resume / cancel -------------------------------------------------
    def resume(self, task_id: str, *, confirmed: bool = False,
               retry_uncertain: bool = False, approval_id: str = "",
               resume_call: Callable[[Task, bool, Mapping | None], Task] | None = None,
               registry_for_task: Callable[[Task], Any] | None = None
               ) -> Task | None:
        data = self.store.get_task(task_id)
        if data is None:
            return None
        task = self._read_task(data)
        resumable = (TaskStatus.WAITING_CONFIRMATION, TaskStatus.PAUSED,
                     TaskStatus.RUNNING)
        if not confirmed or task.status not in resumable:
            return task
        with self.store.task_owner(task_id) as owned:
            if not owned:
                return self._read_task(self.store.get_task(task_id))
            current = self.store.get_task(task_id)
            if current["updated_at"] != data["updated_at"]:
                return self._read_task(current)
            if task.meta.get("pending_call") and resume_call is None:
                return task
            recovering = (task.status is TaskStatus.RUNNING
                          or bool(task.meta.get("recovery")))
            proof = None
            if task.status is TaskStatus.WAITING_CONFIRMATION:
                proof = task.meta.get("approval")
                if (not isinstance(proof, Mapping) or not approval_id
                        or proof.get("id") != approval_id):
                    task.error = ("需要匹配的审批凭证" if proof else
                                  "该任务没有有效审批，请重新发起任务")
                    return task
                step, arguments = self.approval_step(task, proof)
                if step is None or not self.approvals.verify(
                        proof, task, step, arguments):
                    task.error = "确认已过期或操作目标已变更，请重新发起任务"
                    return task
                self._grant_tool(step.capability)
                recovering = False
            if not self._update_task(
                    task_id, status=TaskStatus.RUNNING,
                    from_statuses=(task.status,),
                    expected_updated_at=data["updated_at"],
                    meta={"approval": None} if proof is not None else None):
                return self._read_task(self.store.get_task(task_id))
            task.status = TaskStatus.RUNNING
            task.meta.pop("approval", None)
            try:
                if task.meta.get("pending_call"):
                    return resume_call(task, recovering, proof)
                registry = (registry_for_task(task) if registry_for_task
                            else self.registry)
                if recovering:
                    if task.meta.get("execution_mode") == "cognitive":
                        return self._recover_cognitive(task, registry)
                    if not task.meta.get("replayable_plan"):
                        return self.require_reconciliation(task)
                return self._execute_claimed(
                    task, task.plan,
                    retry_uncertain=retry_uncertain and not recovering,
                    registry=registry, recovering=recovering, approval=proof)
            except Exception as error:
                self._update_task(task_id, status=TaskStatus.FAILED,
                                  error=str(error),
                                  from_statuses=(TaskStatus.RUNNING,))
                raise

    def _recover_cognitive(self, task: Task, registry: Any) -> Task:
        for step in task.plan.steps:
            if step.status is not StepStatus.RUNNING:
                continue
            record, conflict = self.step_receipt(
                task, step, step.arguments, registry)
            if (conflict or (record is None and not (
                    registry.operations is not None
                    and self.was_journaled(step)))
                    or (record is not None
                        and record.status in ("running", "uncertain"))):
                return self.require_reconciliation(task, step)
            if record is None or record.status in ("pending", "claimed"):
                step.status = StepStatus.SKIPPED
                step.error = "已中断，操作尚未开始"
            else:
                step.status = (StepStatus.SUCCEEDED
                               if record.status == "done" else StepStatus.FAILED)
                step.result = self.receipt_result(record, step).to_dict()
                step.error = record.error
            self._save_step(task.task_id, step)
        task.status = TaskStatus.FAILED
        task.error = "模型回合中断。已保留步骤结果，请开始新回合继续。"
        task.meta.pop("recovery", None)
        return self.finish(task, meta={"recovery": None})

    @staticmethod
    def _read_task(data: dict) -> Task:
        plan_data = data.get("plan") or {}
        plan = plan_from_dict(plan_data)
        saved = {item["step_id"]: item for item in data.get("steps", ())}
        for step in plan.steps:
            progress = saved.get(step.step_id)
            if (progress is not None
                    and step.capability == progress["capability"]
                    and step.arguments == progress["arguments"]):
                step.status = StepStatus(progress["status"])
                step.result = progress["result"]
                step.error = progress["error"]
                step.attempts = progress["attempts"]
                step.started_at = progress["started_at"]
                step.finished_at = progress["finished_at"]
        return Task(
            task_id=data["task_id"], session_id=data.get("session_id", ""),
            device_id=data.get("device_id", ""), goal=data.get("goal", ""),
            status=TaskStatus(data["status"]), plan=plan,
            created_at=str(data.get("created_at", "")),
            updated_at=str(data.get("updated_at", "")),
            result=data.get("result") or {}, error=data.get("error") or "",
            meta=data.get("meta") or {},
        )

    def cancel(self, task_id: str) -> bool:
        if self.unit_of_work is not None:
            return self.unit_of_work.cancel_task(task_id)
        return self.store.update_task(
            task_id, status=TaskStatus.CANCELLED, error="用户取消",
            meta={"approval": None, "contract_review": None},
            from_statuses=(TaskStatus.CREATED, TaskStatus.PLANNING,
                           TaskStatus.RUNNING, TaskStatus.PAUSED,
                           TaskStatus.WAITING_CONFIRMATION,
                           TaskStatus.WAITING_CONTRACT_REVIEW))


def _resolve_step_arguments(arguments: Mapping[str, Any],
                            results: Mapping[str, Any]) -> dict[str, Any]:
    from ..capability import _resolve_step_arguments as resolve
    return resolve(arguments, results)


def plan_from_dict(value: Mapping[str, Any]) -> ActionPlan:
    plan = ActionPlan(
        plan_id=str(value.get("plan_id") or new_id("plan")),
        task_id=str(value.get("task_id") or ""),
        goal=str(value.get("goal") or ""),
        policy=dict(value.get("policy") or {}),
        direct=bool(value.get("direct", False)),
        meta=dict(value.get("meta") or {}),
    )
    for raw in value.get("steps") or []:
        if not isinstance(raw, Mapping):
            continue
        try:
            risk = RiskLevel(str(raw.get("risk") or "low"))
        except ValueError:
            risk = RiskLevel.LOW
        try:
            status = StepStatus(str(raw.get("status") or "pending"))
        except ValueError:
            status = StepStatus.PENDING
        plan.steps.append(ActionStep(
            step_id=str(raw.get("step_id") or new_id("step")),
            label=str(raw.get("label") or ""),
            capability=str(raw.get("capability") or ""),
            arguments=dict(raw.get("arguments") or {}),
            depends_on=list(raw.get("depends_on") or []),
            risk=risk,
            requires_confirmation=bool(raw.get("requires_confirmation", False)),
            status=status,
            result=raw.get("result"),
            error=str(raw.get("error") or ""),
            attempts=int(raw.get("attempts") or 0),
            started_at=str(raw.get("started_at") or ""),
            finished_at=str(raw.get("finished_at") or ""),
        ))
    return plan
