"""Transactional state transitions for tasks, plans and execution history."""
from __future__ import annotations

import json
import time
import uuid
from pathlib import Path
from typing import Any, Iterable, Mapping

from . import state_sql
from .artifacts import ArtifactStore
from .execution_state import ExecutionState
from .planning.store import PlanStore
from .sqlite_store import transaction


def _collect(value: Any, key: str, found: set[str]) -> None:
    if isinstance(value, dict):
        item = value.get(key)
        if isinstance(item, str) and item:
            found.add(item)
        for child in value.values():
            _collect(child, key, found)
    elif isinstance(value, (list, tuple)):
        for child in value:
            _collect(child, key, found)


class AgentUnitOfWork:
    """One transaction boundary for projection, history and links."""

    def __init__(self, path: str | Path):
        self.path = Path(path).expanduser()
        # Ensure every schema touched by a finalizer exists before a
        # transaction starts.
        PlanStore(self.path)
        ExecutionState(self.path)
        ArtifactStore(self.path)

    # -- task transitions ------------------------------------------------
    def create_task(self, task: Any, *, replace: bool = True) -> bool:
        with transaction(self.path) as db:
            state_sql.create_task(db, task, replace=replace)
        return True

    def update_task(self, task_id: str, **values: Any) -> bool:
        with transaction(self.path) as db:
            updated = state_sql.update_task(db, task_id, **values)
            return updated

    def start_task(self, task: Any, *, status: Any = "running",
                   plan: Any = None, meta: Mapping[str, Any] | None = None,
                   from_statuses: tuple[str, ...] = ("created", "planning"),
                   expected_updated_at: float | None = None) -> bool:
        """Create and claim a task in one transaction."""
        with transaction(self.path) as db:
            state_sql.create_task(db, task, replace=False)
            updated = state_sql.update_task(
                db, task.task_id, status=status, plan=plan, meta=meta,
                from_statuses=from_statuses,
                expected_updated_at=expected_updated_at)
            if not updated:
                db.rollback()
                return False
            return True

    def save_transition(self, task_id: str, *, step: Any | None = None,
                        only_running: bool = False,
                        now: float | None = None, **task_values: Any) -> bool:
        """Update the task projection and a step in the same transaction."""
        with transaction(self.path) as db:
            updated = state_sql.update_task(
                db, task_id, now=now, **task_values)
            if not updated:
                db.rollback()
                return False
            if step is not None and not state_sql.save_step(
                    db, task_id, step, only_running=only_running, now=now):
                db.rollback()
                return False
            return True

    def save_step(self, task_id: str, step: Any, *,
                  only_running: bool = False) -> bool:
        with transaction(self.path) as db:
            updated = state_sql.save_step(db, task_id, step,
                                          only_running=only_running)
            return updated

    def cancel_task(self, task_id: str, *, error: str = "用户取消") -> bool:
        with transaction(self.path) as db:
            updated = state_sql.update_task(
                db, task_id, status="cancelled", error=error,
                meta={"approval": None, "contract_review": None},
                from_statuses=("created", "planning", "running", "paused",
                               "waiting_confirmation", "waiting_contract_review"))
            return updated

    def save_approval(self, task: Any, step: Any, proof: Mapping[str, Any],
                      *, error: str = "需要用户确认") -> bool:
        task_id = str(getattr(task, "task_id", "") or "")
        if not task_id:
            return False
        step.status = _step_status(step, "pending")
        step.error = error
        now = time.time()
        with transaction(self.path) as db:
            state_sql.save_step(db, task_id, step, now=now)
            updated = state_sql.update_task(
                db, task_id, status="waiting_confirmation", error=error,
                meta={"approval": dict(proof), "pending_call":
                      getattr(task, "meta", {}).get("pending_call"),
                      "recovery": None},
                from_statuses=("running",), now=now)
            if updated:
                state_sql.append_event(
                    db, "task.approval_requested", task_id=task_id, now=now,
                    payload={"step_id": str(getattr(step, "step_id", "") or ""),
                             "capability": str(getattr(step, "capability", "") or ""),
                             "approval_id": str(proof.get("id") or "")})
            return updated

    def save_reconciliation(self, task: Any, step: Any | None = None,
                            *, error: str = "任务在执行期间中断，外部结果需要核验"
                            ) -> bool:
        task_id = str(getattr(task, "task_id", "") or "")
        if not task_id:
            return False
        recovery = {"kind": "reconciliation_required",
                    "step_id": str(getattr(step, "step_id", "") or "")}
        now = time.time()
        with transaction(self.path) as db:
            updated = state_sql.update_task(
                db, task_id, status="paused", error=error,
                meta={"recovery": recovery}, from_statuses=("running",),
                now=now)
            if updated:
                state_sql.append_event(
                    db, "task.reconciliation_required", task_id=task_id, now=now,
                    payload={"step_id": recovery["step_id"], "error": error[:500]})
            return updated

    # -- plan checkpoints ------------------------------------------------
    def save_plan(self, run: Any) -> bool:
        plan = getattr(run, "plan", None)
        if plan is None:
            return False
        with transaction(self.path) as db:
            state_sql.save_plan(db, run)
        return True

    def retain_artifacts(self, artifact_ids: Iterable[str], *, owner_type: str,
                         owner_id: str) -> int:
        with transaction(self.path) as db:
            linked = state_sql.link_artifacts(
                db, artifact_ids, owner_type=owner_type, owner_id=owner_id)
        return linked

    def finalize_task(self, task: Any,
                      from_statuses: tuple[str, ...] | None = ("running",)) -> bool:
        """Write task, steps, artifact links, event and run atomically."""
        task_id = str(getattr(task, "task_id", "") or "")
        if not task_id:
            return False
        status = getattr(task, "status", "")
        status = status.value if hasattr(status, "value") else str(status)
        plan = getattr(task, "plan", None)
        steps = list(getattr(plan, "steps", ()) or ())
        meta = dict(getattr(task, "meta", {}) or {})
        now = time.time()
        from .protocol import to_jsonable
        artifact_ids: set[str] = set()
        operation_ids: set[str] = set()
        _collect(to_jsonable(getattr(task, "result", {}) or {}),
                 "artifact_id", artifact_ids)
        for step in steps:
            step_value = to_jsonable(getattr(step, "result", None))
            _collect(step_value, "artifact_id", artifact_ids)
            _collect(step_value, "operation_id", operation_ids)
        plan_json = meta.get("task_plan")
        if not isinstance(plan_json, dict):
            plan_json = plan.to_dict() if plan is not None else {}
        run_id = f"run_task_{task_id}_{uuid.uuid4().hex[:8]}"
        with transaction(self.path) as db:
            updated = state_sql.update_task(
                db, task_id, status=status,
                plan=plan, result=to_jsonable(getattr(task, "result", {}) or {}),
                error=str(getattr(task, "error", "") or ""), meta=meta,
                from_statuses=from_statuses, now=now)
            if not updated:
                db.rollback()
                return False
            for step in steps:
                state_sql.save_step(db, task_id, step, now=now)
            state_sql.link_artifacts(
                db, artifact_ids, owner_type="task", owner_id=task_id, now=now)
            result_value = to_jsonable(getattr(task, "result", {}) or {})
            usage = (dict(result_value.get("usage") or {})
                     if isinstance(result_value, Mapping) else {})
            metrics = {
                "steps": len(steps),
                "artifacts": sorted(artifact_ids),
                "operations": sorted(operation_ids),
                "execution_mode": str(meta.get("execution_mode") or ""),
                "tool_calls": int(result_value.get("tool_calls") or 0)
                if isinstance(result_value, Mapping) else 0,
                "iterations": int(result_value.get("iterations") or 0)
                if isinstance(result_value, Mapping) else 0,
            }
            if usage:
                metrics["usage"] = usage
            if str(meta.get("execution_mode") or "") != "plan":
                state_sql.record_execution_run(
                    db, run_id=run_id, task_id=task_id,
                    plan_id=str(getattr(plan, "plan_id", "") or ""),
                    status=status, plan=plan_json, metrics=metrics,
                    error=str(getattr(task, "error", "") or ""),
                    finished_at=now, now=now)
            state_sql.append_event(
                db, "task.finalized", task_id=task_id, now=now,
                payload={"status": status, "run_id": run_id,
                         "artifacts": sorted(artifact_ids),
                         "operations": sorted(operation_ids)})
        return True

    def finalize_plan(self, run: Any, *, run_id: str = "") -> dict[str, Any]:
        plan = getattr(run, "plan", None)
        if plan is None:
            return {"run_id": "", "plan_id": "", "task_id": ""}
        plan_id = str(getattr(plan, "plan_id", "") or "")
        task_id = str(getattr(plan, "task_id", "") or "")
        status = getattr(run, "status", "")
        status = status.value if hasattr(status, "value") else str(status)
        run_id = run_id or f"run_{int(time.time() * 1000)}_{plan_id[-12:]}"
        now = time.time()
        from .protocol import to_jsonable
        artifact_ids: set[str] = set()
        operation_ids: set[str] = set()
        for node in getattr(plan, "nodes", ()):
            for value in (to_jsonable(getattr(node, "result", None)),
                          to_jsonable(getattr(node, "metadata", {}) or {})):
                _collect(value, "artifact_id", artifact_ids)
                _collect(value, "operation_id", operation_ids)
        metrics = dict(getattr(run, "metrics", {}) or {})
        if artifact_ids:
            metrics["artifacts"] = sorted(artifact_ids)
        if operation_ids:
            metrics["operations"] = sorted(operation_ids)
        with transaction(self.path) as db:
            state_sql.save_plan(db, run, now=now)
            state_sql.link_artifacts(
                db, artifact_ids, owner_type="plan", owner_id=plan_id, now=now)
            state_sql.record_execution_run(
                db, run_id=run_id, task_id=task_id, plan_id=plan_id,
                status=status, plan=plan.as_dict(), metrics=metrics,
                error=str(getattr(run, "error", "") or ""),
                started_at=float(getattr(run, "started_at", 0) or 0),
                finished_at=float(getattr(run, "finished_at", 0) or 0), now=now)
        return {"run_id": run_id, "plan_id": plan_id, "task_id": task_id}


def _step_status(step: Any, fallback: str) -> Any:
    from .protocol import StepStatus
    try:
        return StepStatus(fallback)
    except ValueError:
        return getattr(step, "status", fallback)
