"""Composition layer for planning, execution and durable checkpoints."""
from __future__ import annotations

from contextlib import nullcontext

import threading
import time
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping

from .models import NodeKind, NodeStatus, PlanStatus, TaskPlan
from .planner import PlanPlanner, capability_names
from .search import PlanSearch
from .runtime import Executor, NodeContext, PlanRun, PlanRuntime
from .semantic import SemanticEnvironment, validate_semantics
from .simulator import simulate_plan
from .store import PlanStore


class PlanService:
    def __init__(self, *, planner: PlanPlanner | None = None,
                 runtime: PlanRuntime | None = None,
                 store: PlanStore | str | Path | None = None,
                 search: PlanSearch | None = None,
                 memory: Any | None = None,
                 learner: Any | None = None,
                 capability_learner: Any | None = None,
                 capability_semantics: Any | None = None,
                 events: Any | None = None,
                 execution_state: Any | None = None,
                 unit_of_work: Any | None = None,
                 cost_tracker: Any | None = None,
                 telemetry: Any | None = None,
                 recovery: Callable[[Any, str], Any] | None = None,
                 replanner: Callable[[Any, str, Any], Any] | None = None,
                 reconciler: Callable[[Any, str, Any, Any], Any] | None = None,
                 max_replans: int = 1):
        self.planner = planner or PlanPlanner()
        self.runtime = runtime or PlanRuntime(
            recovery=recovery, replanner=replanner,
            reconciler=reconciler, max_replans=max_replans)
        if runtime is not None and recovery is not None:
            self.runtime.recovery = recovery
        if runtime is not None and replanner is not None:
            self.runtime.replanner = replanner
        if runtime is not None and reconciler is not None:
            self.runtime.reconciler = reconciler
        if runtime is not None:
            self.runtime.max_replans = max(0, int(max_replans))
        self.max_replans = max(0, int(max_replans))
        self.store = (store if isinstance(store, PlanStore)
                      else PlanStore(store) if store is not None else None)
        self.memory = memory
        self.learner = learner
        self.capability_learner = capability_learner
        self.capability_semantics = capability_semantics
        self.events = events
        self.execution_state = execution_state
        self.unit_of_work = unit_of_work
        self.cost_tracker = cost_tracker
        self.telemetry = telemetry
        if self.events is not None and hasattr(self.events, "append_agent_event"):
            self.runtime.event_sink = self.events.append_agent_event
        self.search = search or PlanSearch(self.planner, memory=memory, samples=1)

    def _event(self, kind: str, plan: TaskPlan, *, payload: dict[str, Any]) -> None:
        if self.events is None:
            return
        try:
            self.events.append_agent_event(
                kind, task_id=plan.task_id, plan_id=plan.plan_id,
                payload=payload)
        except Exception:
            pass

    def plan(self, goal: str, *, provider: Any | None = None,
             tools: Iterable[Mapping[str, Any]] | None = None,
             context: Mapping[str, Any] | None = None) -> TaskPlan:
        return self.search.search(goal, provider=provider, tools=tools,
                                  context=context)

    def run(self, plan: TaskPlan, execute: Executor, *,
            cancellation: threading.Event | None = None,
            persist: bool = True,
            semantic_environment: SemanticEnvironment | None = None) -> PlanRun:
        if semantic_environment is not None and self.capability_semantics is not None:
            simulation = simulate_plan(
                plan, semantics=self.capability_semantics,
                app=semantic_environment.active_app,
                foreground=semantic_environment.active_app,
                text=semantic_environment.screen_text, strict=False)
            if not simulation.ok:
                run = PlanRun(plan=plan, status=PlanStatus.FAILED,
                              error="; ".join(item.message
                                              for item in simulation.issues
                                              if item.severity == "error"),
                              finished_at=__import__("time").monotonic())
                run.metrics["simulation"] = simulation.as_dict()
                if persist:
                    self._after_run(plan, run)
                return run
        if semantic_environment is not None:
            validation = validate_semantics(plan, semantic_environment)
            if not validation.ok:
                run = PlanRun(plan=plan, status=PlanStatus.FAILED,
                              error="; ".join(item.message
                                              for item in validation.errors),
                              finished_at=__import__("time").monotonic())
                run.metrics["semantic"] = validation.as_dict()
                if persist:
                    self._after_run(plan, run)
                return run
        if not plan.plan_id:
            plan = plan.fresh_copy(task_id=plan.task_id)
        if self.store is None or not persist:
            return self._run_owned(plan, execute, cancellation, persist=False)
        while True:
            with self.store.owner(plan.plan_id) as owned:
                if owned and self.store.load(plan.plan_id) is None:
                    return self._run_owned(plan, execute, cancellation, persist=True)
            # Collision with an existing execution or a concurrent admission.
            plan = plan.fresh_copy(task_id=plan.task_id)

    def _run_owned(self, plan: TaskPlan, execute: Executor,
                   cancellation: threading.Event | None, *, persist: bool,
                   resumed: bool = False,
                   approved_nodes: frozenset[str] = frozenset()) -> PlanRun:
        started = False

        def checkpoint(run: PlanRun) -> None:
            nonlocal started
            if persist and self.store is not None:
                if self.unit_of_work is not None:
                    self.unit_of_work.save_plan(run)
                else:
                    self.store.save(run)
            if not started:
                started = True
                self._event("plan.resumed" if resumed else "plan.started", plan, payload={
                    "goal": plan.goal[:500],
                    "nodes": len(plan.nodes),
                    "capabilities": [node.capability for node in plan.nodes
                                     if node.capability],
                })

        span = (self.telemetry.span(
            "plan.run", plan_id=plan.plan_id, task_id=plan.task_id,
            resumed=resumed) if self.telemetry is not None
            else nullcontext())
        with span:
            run = self.runtime.run(plan, execute, cancellation=cancellation,
                                   checkpoint=checkpoint,
                                   approved_nodes=approved_nodes)
        self._after_run(plan, run)
        return run

    def _after_run(self, plan: TaskPlan, run: PlanRun) -> None:
        usage: dict[str, Any] = {}
        tool_calls = 0
        iterations = 0
        for node in plan.nodes:
            value = node.result if isinstance(node.result, Mapping) else {}
            if isinstance(value.get("usage"), Mapping):
                for key, item in value["usage"].items():
                    if isinstance(item, (int, float)):
                        usage[key] = usage.get(key, 0) + item
                    else:
                        usage[key] = item
            tool_calls += int(value.get("tool_calls") or 0)
            iterations += int(value.get("iterations") or 0)
        if usage:
            run.metrics["usage"] = usage
        if tool_calls:
            run.metrics["tool_calls"] = tool_calls
        if iterations:
            run.metrics["iterations"] = iterations
        if self.cost_tracker is not None and run.metrics.get("usage"):
            self.cost_tracker.apply(
                run.metrics, model=str(plan.metadata.get("model") or ""))
        if self.unit_of_work is not None:
            try:
                self.unit_of_work.finalize_plan(run)
            except Exception as error:
                run.status = PlanStatus.FAILED
                run.error = f"state finalization failed: {error}"
                run.metrics["persistence_error"] = str(error)
                try:
                    if self.store is not None:
                        self.store.save(run)
                except Exception as fallback_error:
                    run.metrics["persistence_fallback_error"] = str(fallback_error)
                self._event("plan.finalize_failed", plan, payload={
                    "error": str(error)[:500]})
        elif self.execution_state is not None:
            try:
                self.execution_state.record(run)
            except Exception as error:
                run.status = PlanStatus.FAILED
                run.error = f"execution history failed: {error}"
                run.metrics["persistence_error"] = str(error)
        if self.memory is not None:
            try:
                self.memory.remember(
                    plan, run, tools=[node.capability for node in plan.nodes
                                      if node.capability])
            except Exception:
                pass
        if self.capability_learner is not None:
            try:
                self.capability_learner.observe_plan(plan, run)
            except Exception:
                pass
        if self.learner is not None:
            try:
                attribution = self.learner.observe(plan, run)
                run.metrics["attribution"] = attribution.as_dict()
            except Exception:
                pass
        if self.telemetry is not None:
            self.telemetry.metric(
                "plan.latency_ms",
                float(max(0.0, run.finished_at - run.started_at) * 1000),
                plan_id=plan.plan_id, status=run.status.value)
            self.telemetry.metric(
                "plan.cost_usd", float(run.metrics.get("cost_usd") or 0.0),
                plan_id=plan.plan_id, model=str(run.metrics.get("cost_model") or ""))
        self._event("plan.finished", plan, payload={
            "status": run.status.value,
            "error": run.error[:500],
            "metrics": dict(run.metrics or {}),
        })

    def run_capabilities(self, plan: TaskPlan, registry: Any, *,
                         session_id: str = "", task_id: str = "",
                         verifier: Any | None = None,
                         approved_nodes: Iterable[str] = (),
                         cancellation: threading.Event | None = None,
                         persist: bool = True,
                         flow_context: Any | None = None,
                         flow_tracker: Any | None = None,
                         taint_tracker: Any | None = None) -> PlanRun:
        """Run a plan through the capability boundary with an optional adapter verifier."""
        from .executor import CapabilityPlanExecutor

        execute = CapabilityPlanExecutor(
            registry, session_id=session_id, task_id=task_id,
            approved_nodes=approved_nodes,
            verifier=getattr(verifier, "verify", verifier),
            flow_context=flow_context,
            flow_tracker=flow_tracker, taint_tracker=taint_tracker,
        )
        return self.run(plan, execute, cancellation=cancellation, persist=persist)

    def resume(self, plan_id: str, execute: Executor, *,
               cancellation: threading.Event | None = None,
               replay_uncertain: bool = False,
               approved_nodes: Iterable[str] = ()) -> PlanRun | None:
        if self.store is None:
            return None
        # Kept for protocol compatibility, but a flag cannot prove that a
        # previous effect did not happen.
        with self.store.owner(plan_id) as owned:
            if not owned:
                return None
            stored = self.store.load(plan_id)
            if stored is None:
                return None
            return self._resume_owned(stored, execute, cancellation, approved_nodes)

    def _resume_owned(self, stored: PlanRun, execute: Executor,
                      cancellation: threading.Event | None,
                      approved_nodes: Iterable[str]) -> PlanRun:
        plan = stored.plan
        interrupted = [node for node in plan.nodes if node.status is NodeStatus.RUNNING]
        if interrupted or any(node.status is NodeStatus.UNCERTAIN for node in plan.nodes):
            if stored.status is PlanStatus.UNCERTAIN and not interrupted:
                return stored
            for node in interrupted:
                node.status = NodeStatus.UNCERTAIN
                node.error = node.error or "previous attempt was interrupted"
            stored.status = PlanStatus.UNCERTAIN
            stored.error = "one or more nodes have an uncertain outcome"
            stored.metrics = PlanRuntime._metrics(plan)
            if self.unit_of_work is not None:
                self.unit_of_work.save_plan(stored)
            else:
                PlanRuntime._checkpoint(self.store.save, stored)
            return stored
        if stored.status in (PlanStatus.SUCCEEDED, PlanStatus.FAILED,
                             PlanStatus.CANCELLED, PlanStatus.UNCERTAIN):
            return stored
        authorized = {str(item) for item in approved_nodes}
        waiting = {node.id for node in plan.nodes if node.status is NodeStatus.WAITING_APPROVAL}
        approved = frozenset(waiting & authorized)
        if waiting and not approved:
            return stored
        for node in plan.nodes:
            # Approval is passed to the executor out-of-band.  Never persist
            # "confirmed" in plan metadata; old runs may still carry it.
            node.metadata.pop("confirmed", None)
            if node.status is NodeStatus.WAITING_APPROVAL and node.id in approved:
                node.status = NodeStatus.PENDING
                node.error = ""
                # The previous proof is consumed by verification.  If the
                # approved call asks for approval again, issue a fresh one.
                node.metadata.pop("approval", None)
                node.metadata.pop("approval_step", None)
                continue
            if node.status in (NodeStatus.READY, NodeStatus.PAUSED):
                node.status = NodeStatus.PENDING
        return self._run_owned(plan, execute, cancellation, persist=True, resumed=True,
                               approved_nodes=approved)

    def list(self, *, limit: int = 50) -> list[dict[str, Any]]:
        return self.store.list(limit=limit) if self.store is not None else []

    def feedback(self, memory_id: int, *, positive: bool = True) -> bool:
        if self.memory is None:
            return False
        try:
            return bool(self.memory.feedback(memory_id, positive=positive))
        except Exception:
            return False


def capabilities_from_tools(tools: Iterable[Mapping[str, Any]] | None) -> list[str]:
    return capability_names(tools)
