"""Parallel, resource-aware plan execution with checkpoint hooks."""
from __future__ import annotations

import threading
import time
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, field, replace
from typing import Any, Callable, Mapping

from .models import (
    Evidence, NodeStatus, PlanNode, PlanStatus, TaskPlan,
)
from ..taint import SIDE_EFFECTS, UNTRUSTED_SOURCES


class PlanCheckpointError(RuntimeError):
    """Execution stopped because its durable state could not be committed."""

    def __init__(self, plan_id: str):
        super().__init__("plan checkpoint commit failed")
        self.plan_id = plan_id


@dataclass
class NodeResult:
    ok: bool
    output: Any = None
    evidence: list[Evidence] = field(default_factory=list)
    error: str = ""
    retryable: bool = False
    meta: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any] | None) -> "NodeResult":
        value = value if isinstance(value, Mapping) else {}
        evidence = [Evidence.from_dict(item) for item in value.get("evidence") or []
                    if isinstance(item, Mapping)]
        meta = dict(value.get("meta") or {})
        if value.get("requires_confirmation") is True:
            meta["requires_confirmation"] = True
        if value.get("timed_out") is True and not meta.get("overloaded"):
            meta["uncertain"] = True
        return cls(
            ok=value.get("ok") is True,
            output=value.get("output"),
            evidence=evidence,
            error=str(value.get("error") or ""),
            retryable=bool(value.get("retryable", False)),
            meta=meta,
        )


@dataclass
class NodeContext:
    node: PlanNode
    run: "PlanRun"
    cancel: threading.Event
    deadline: float
    clock: Callable[[], float] = time.monotonic
    stop: threading.Event = field(default_factory=threading.Event)

    def cancelled(self) -> bool:
        return (self.cancel.is_set() or self.stop.is_set()
                or self.clock() >= self.deadline)

    def check(self) -> None:
        if self.cancel.is_set():
            raise RuntimeError("plan cancelled")
        if self.stop.is_set() or self.clock() >= self.deadline:
            raise TimeoutError("node budget exhausted")


@dataclass
class PlanRun:
    plan: TaskPlan
    status: PlanStatus = PlanStatus.CREATED
    error: str = ""
    started_at: float = 0.0
    finished_at: float = 0.0
    metrics: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "plan": self.plan.as_dict(),
            "status": self.status.value if isinstance(self.status, PlanStatus) else str(self.status),
            "error": self.error,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "metrics": dict(self.metrics),
        }


Checkpoint = Callable[[PlanRun], None]
Executor = Callable[[PlanNode, NodeContext], NodeResult | Mapping[str, Any]]


class PlanRuntime:
    """Execute a typed plan; independent resource branches may run in parallel."""

    def __init__(self, *, max_workers: int = 4, clock: Callable[[], float] = time.monotonic,
                 recovery: Callable[[PlanNode, str], Any] | None = None,
                 replanner: Callable[[PlanNode, str, "PlanRun"],
                                     Any] | None = None,
                 reconciler: Callable[[PlanNode, str, "PlanRun", NodeContext],
                                      Any] | None = None,
                 max_replans: int = 2):
        self.max_workers = max(1, int(max_workers))
        self.clock = clock
        self.recovery = recovery
        self.replanner = replanner
        self.reconciler = reconciler
        self.max_replans = max(0, int(max_replans))
        self.settle_seconds = 2.0
        self.event_sink: Callable[..., Any] | None = None

    def _emit(self, kind: str, *, plan: TaskPlan, node: PlanNode | None = None,
              payload: Mapping[str, Any] | None = None) -> None:
        if self.event_sink is None:
            return
        try:
            self.event_sink(
                kind, plan_id=plan.plan_id, task_id=plan.task_id,
                node_id=node.id if node is not None else "",
                payload=dict(payload or {}))
        except Exception:
            pass

    def run(self, plan: TaskPlan, execute: Executor, *,
            cancellation: threading.Event | None = None,
            checkpoint: Checkpoint | None = None,
            approved_nodes: frozenset[str] = frozenset()) -> PlanRun:
        self._apply_taint_guard(plan)
        from ..resources import capability_resources
        for node in plan.nodes:
            if node.capability:
                extra = capability_resources(node.capability)
                if extra:
                    node.resources = tuple(dict.fromkeys(
                        (*node.resources, *extra)))
        run = PlanRun(plan=plan, status=PlanStatus.RUNNING,
                      started_at=self.clock())
        errors = plan.validate()
        if errors:
            run.status = PlanStatus.FAILED
            run.error = "; ".join(errors)
            run.finished_at = self.clock()
            self._checkpoint(checkpoint, run)
            return run
        cancel = cancellation or threading.Event()
        stop = threading.Event()
        active: dict[Future, tuple[PlanNode, NodeContext]] = {}
        active_resources: set[str] = set()
        self._checkpoint(checkpoint, run)
        executor = ThreadPoolExecutor(max_workers=self.max_workers)
        try:
            while True:
                if cancel.is_set():
                    self._cancel_pending(plan)
                    break
                if run.status is PlanStatus.PAUSED:
                    break
                active_ids = {node.id for node, _ in active.values()}
                if any(node.status is NodeStatus.UNCERTAIN or
                       (node.status is NodeStatus.RUNNING and node.id not in active_ids)
                       for node in plan.nodes):
                    break
                waiting = any(node.status is NodeStatus.WAITING_APPROVAL
                              for node in plan.nodes)
                allowed = approved_nodes if waiting else None
                if any(node.status is NodeStatus.PAUSED for node in plan.nodes):
                    break
                if waiting and not active and not any(
                        node.id in approved_nodes for node in plan.ready_nodes()):
                    break
                if not active and not self._has_runnable(plan):
                    break
                now = self.clock()
                if (now - run.started_at >= self._plan_seconds(plan)
                        or any(now >= context.deadline for _, context in active.values())):
                    run.status = PlanStatus.PAUSED
                    run.error = "plan or node wall-clock budget exhausted"
                    stop.set()
                    break
                self._schedule(plan, execute, run, active, active_resources,
                               cancel, stop, executor, checkpoint, allowed)
                if not active:
                    if not self._skip_blocked(plan):
                        break
                    self._checkpoint(checkpoint, run)
                    continue
                done, _ = wait(list(active), timeout=0.2,
                               return_when=FIRST_COMPLETED)
                for future in done:
                    node, context = active.pop(future)
                    active_resources.difference_update(node.resources)
                    self._finish_node(run, node, future, context, checkpoint)
            if active:
                done, _ = wait(list(active), timeout=self.settle_seconds)
                # Collect known outcomes without asking the sibling to run again.
                for future in done:
                    node, context = active.pop(future)
                    self._finish_node(run, node, future, context, checkpoint)
                for future, (node, context) in active.items():
                    if future.cancel():
                        self._mark_not_started(node, context)
        finally:
            stop.set()
            executor.shutdown(wait=False, cancel_futures=True)

        if cancel.is_set():
            self._cancel_pending(plan)
        for node in plan.nodes:
            if node.status is NodeStatus.RUNNING:
                node.status = NodeStatus.UNCERTAIN
                node.error = "started node did not settle"
        while self._skip_blocked(plan):
            pass
        run.finished_at = self.clock()
        statuses = {node.status for node in plan.nodes}
        if NodeStatus.UNCERTAIN in statuses:
            run.status = PlanStatus.UNCERTAIN
            run.error = "one or more nodes have an uncertain outcome"
        elif cancel.is_set():
            run.status = PlanStatus.CANCELLED
            run.error = "plan cancelled"
        elif run.status is PlanStatus.PAUSED:
            pass
        elif NodeStatus.WAITING_APPROVAL in statuses:
            run.status = PlanStatus.PAUSED
            run.error = run.error or "one or more nodes require approval"
        elif NodeStatus.PAUSED in statuses:
            run.status = PlanStatus.PAUSED
            run.error = run.error or "one or more nodes paused"
        elif NodeStatus.FAILED in statuses or NodeStatus.SKIPPED in statuses:
            run.status = PlanStatus.FAILED
            run.error = run.error or next(
                (node.error for node in plan.nodes
                 if node.status in (NodeStatus.FAILED, NodeStatus.SKIPPED)), "plan failed")
        elif NodeStatus.CANCELLED in statuses:
            run.status = PlanStatus.CANCELLED
        elif statuses == {NodeStatus.DONE}:
            run.status = PlanStatus.SUCCEEDED
        else:
            run.status = PlanStatus.FAILED
            run.error = "plan contains unfinished nodes that cannot proceed"
        replans = int(run.metrics.get("replans") or 0)
        reconciled = int(run.metrics.get("reconciled") or 0)
        run.metrics = self._metrics(plan)
        if replans:
            run.metrics["replans"] = replans
        if reconciled:
            run.metrics["reconciled"] = reconciled
        self._checkpoint(checkpoint, run)
        return run

    def _schedule(self, plan: TaskPlan, execute: Executor, run: PlanRun,
                  active: dict[Future, tuple[PlanNode, NodeContext]],
                  active_resources: set[str], cancel: threading.Event,
                  stop: threading.Event, executor: ThreadPoolExecutor,
                  checkpoint: Checkpoint | None,
                  allowed: frozenset[str] | None) -> None:
        for node in plan.ready_nodes():
            if cancel.is_set():
                break
            if allowed is not None and node.id not in allowed:
                continue
            resources = set(node.resources)
            if resources & active_resources:
                continue
            if len(active) >= self.max_workers:
                break
            node.status = NodeStatus.RUNNING
            node.attempts += 1
            node.started_at = self.clock()
            node.finished_at = 0.0
            node.error = ""
            context = NodeContext(node=node, run=run, cancel=cancel,
                                  deadline=self.clock() + node.budget.max_seconds,
                                  clock=self.clock, stop=stop)
            self._checkpoint(checkpoint, run)
            self._emit("node.started", plan=plan, node=node, payload={
                "capability": node.capability, "attempt": node.attempts,
                "goal": node.goal[:300],
            })
            future = executor.submit(self._invoke, execute, node, context)
            active[future] = (node, context)
            active_resources.update(resources)

    def _invoke(self, execute: Executor, node: PlanNode,
                context: NodeContext) -> NodeResult:
        if context.cancelled():
            return NodeResult(False, meta={"not_started": True})
        try:
            value = execute(node, context)
            if isinstance(value, NodeResult):
                return value
            return NodeResult.from_mapping(value)
        except Exception as error:
            return NodeResult(False, error=str(error), meta={"uncertain": True})

    def _finish_node(self, run: PlanRun, node: PlanNode,
                     future: Future, context: NodeContext,
                     checkpoint: Checkpoint | None) -> None:
        try:
            result = future.result()
        except Exception as error:
            result = NodeResult(False, error=str(error), meta={"uncertain": True})
        node.finished_at = self.clock()
        node.result = result.output
        node.evidence = list(result.evidence)
        node.metadata.update(dict(result.meta or {}))
        if node.finished_at > context.deadline:
            node.metadata["budget_exceeded"] = True
            if self._has_runnable(run.plan):
                run.status = PlanStatus.PAUSED
                run.error = "plan or node wall-clock budget exhausted"
        if result.meta.get("uncertain"):
            node.status = NodeStatus.UNCERTAIN
            node.error = result.error or "node outcome uncertain"
        elif result.meta.get("not_started"):
            self._mark_not_started(node, context)
        elif result.meta.get("requires_confirmation"):
            node.status = NodeStatus.WAITING_APPROVAL
            node.error = result.error or "requires user approval"
        elif result.meta.get("paused"):
            node.status = NodeStatus.PAUSED
            node.error = result.error or result.meta.get("pause_reason") or "node paused"
        elif result.ok:
            node.status = NodeStatus.DONE
            node.error = ""
        elif result.retryable and node.attempts < node.max_attempts:
            node.status = NodeStatus.PENDING
            node.error = result.error or "node failed"
        else:
            node.status = NodeStatus.FAILED
            node.error = result.error or "node failed"
        if node.status is NodeStatus.FAILED and self.reconciler is not None:
            reconciled = self._reconcile_node(run, node, context)
            if reconciled == "done":
                self._checkpoint(checkpoint, run)
                self._emit("node.reconciled", plan=run.plan, node=node,
                           payload={"status": "done", "error": ""})
                return
            if reconciled == "unknown":
                self._checkpoint(checkpoint, run)
                self._emit("node.reconciled", plan=run.plan, node=node,
                           payload={"status": "unknown", "error": node.error})
                return
        replanned = None
        if node.status is NodeStatus.FAILED and self.replanner is not None:
            replanned = self._replan_node(run, node)
        recovered = None
        if (replanned is None and node.status is NodeStatus.FAILED
                and self.recovery is not None):
            recovered = self._recover_node(run.plan, node)
        self._checkpoint(checkpoint, run)
        if replanned is not None:
            self._emit("node.replanned", plan=run.plan, node=replanned[0],
                       payload={"from": node.capability,
                                "nodes": [item.id for item in replanned],
                                "error": node.error})
            return
        if recovered is not None:
            self._emit("node.recovered", plan=run.plan, node=recovered,
                       payload={"from": node.capability, "error": node.error,
                                "capability": recovered.capability,
                                "attempt": node.attempts})
            return
        retry = node.status is NodeStatus.PENDING
        self._emit("node.retry" if retry else "node.finished", plan=run.plan, node=node,
                   payload={"status": node.status.value, "error": node.error,
                            "attempt": node.attempts, "duration_ms": int(
                                max(0.0, node.finished_at - node.started_at) * 1000)})

    def _reconcile_node(self, run: PlanRun, node: PlanNode,
                        context: NodeContext) -> str:
        try:
            value = self.reconciler(
                node, node.error or "node failed", run, context)
        except Exception:
            return "not_done"
        if isinstance(value, str):
            status, payload = value, {}
        elif isinstance(value, Mapping):
            status = str(value.get("status") or "")
            payload = dict(value)
        else:
            return "not_done"
        status = status.lower()
        if status in ("done", "succeeded", "ok"):
            node.status = NodeStatus.DONE
            node.error = ""
            node.result = payload.get("output", payload.get("result"))
            evidence = payload.get("evidence") or []
            node.evidence = [Evidence.from_dict(item) for item in evidence
                             if isinstance(item, Mapping)]
            node.finished_at = self.clock()
            run.metrics["reconciled"] = int(run.metrics.get("reconciled") or 0) + 1
            return "done"
        if status in ("unknown", "uncertain"):
            node.status = NodeStatus.UNCERTAIN
            node.error = str(payload.get("reason") or
                             "副作用结果不确定，需要人工核验")
            node.finished_at = self.clock()
            return "unknown"
        if status in ("not_done", "not-done", "failed", "pre_effect"):
            node.metadata["replan_safe"] = True
            return "not_done"
        return "not_done"

    def _replan_node(self, run: PlanRun,
                     node: PlanNode) -> list[PlanNode] | None:
        """Replace a failed node with a bounded replacement fragment."""
        if node.metadata.get("replan_attempted"):
            return None
        if int(run.metrics.get("replans") or 0) >= self.max_replans:
            return None
        try:
            fragment = self.replanner(node, node.error or "node failed", run)
        except Exception:
            return None
        if fragment is None:
            return None
        if isinstance(fragment, PlanNode):
            fragment = [fragment]
        if not isinstance(fragment, (list, tuple)) or not fragment:
            return None
        nodes = [item for item in fragment if isinstance(item, PlanNode)]
        if not nodes:
            return None
        first = replace(nodes[0], id=node.id)
        replacements = [first]
        used = {item.id for item in run.plan.nodes if item.id != node.id}
        previous = node.id
        id_map = {nodes[0].id: node.id}
        for index, item in enumerate(nodes[1:], start=1):
            candidate = item.id or f"{node.id}:r{index}"
            while candidate in used:
                candidate += "_"
            id_map[item.id] = candidate
            item = replace(item, id=candidate)
            used.add(candidate)
            replacements.append(item)
        last = replacements[-1].id
        # Preserve original dependencies and rewire dependents to the fragment tail.
        first = replace(
            first,
            depends_on=tuple(depend for depend in node.depends_on
                             if depend != first.id),
            status=NodeStatus.PENDING, attempts=0, result=None, evidence=[],
            error="", started_at=0.0, finished_at=0.0,
            metadata={**dict(first.metadata), "replan_attempted": True,
                      "replanned_from": node.capability})
        replacements[0] = first
        for index, item in enumerate(replacements[1:], start=1):
            deps = tuple(id_map.get(depend, depend)
                         for depend in item.depends_on
                         if depend not in (node.id, item.id))
            deps = tuple(depend for depend in deps
                         if depend not in (node.id, item.id))
            if not deps:
                deps = (previous,)
            replacements[index] = replace(
                item, depends_on=deps, status=NodeStatus.PENDING,
                attempts=0, result=None, evidence=[], error="",
                started_at=0.0, finished_at=0.0,
                metadata={**dict(item.metadata), "replan_attempted": True,
                          "replanned_from": node.capability})
            previous = item.id
        for item in run.plan.nodes:
            if item.id == node.id:
                continue
            if node.id in item.depends_on:
                item.depends_on = tuple(
                    last if depend == node.id else depend
                    for depend in item.depends_on)
        for index, item in enumerate(run.plan.nodes):
            if item.id == node.id:
                run.plan.nodes[index:index + 1] = replacements
                break
        else:
            return None
        run.metrics["replans"] = int(run.metrics.get("replans") or 0) + 1
        return replacements

    def _recover_node(self, plan: TaskPlan,
                      node: PlanNode) -> PlanNode | None:
        """Ask the recovery hook for one replacement attempt.

        The replacement keeps the node id so dependency edges stay valid.  A
        hook may return a capability name, a partial node mapping or a complete
        ``PlanNode``.  Only one recovery per node is allowed to prevent loops.
        """
        if node.metadata.get("recovery_attempted"):
            return None
        try:
            alternative = self.recovery(node, node.error or "node failed")
        except Exception:
            return None
        if alternative is None:
            return None
        if isinstance(alternative, PlanNode):
            candidate = alternative
        elif isinstance(alternative, Mapping):
            updates = {key: alternative[key] for key in
                       ("capability", "arguments", "goal", "kind", "resources")
                       if key in alternative}
            try:
                candidate = replace(node, **updates)
            except (TypeError, ValueError):
                return None
        elif isinstance(alternative, str) and alternative.strip():
            candidate = replace(node, capability=alternative.strip())
        else:
            return None
        metadata = dict(candidate.metadata)
        metadata["recovery_attempted"] = True
        metadata["recovered_from"] = node.capability
        candidate = replace(
            candidate, id=node.id, status=NodeStatus.PENDING,
            attempts=node.attempts, result=None, evidence=[], error="",
            started_at=0.0, finished_at=0.0,
            max_attempts=max(node.max_attempts, node.attempts + 1),
            metadata=metadata)
        for index, item in enumerate(plan.nodes):
            if item.id == node.id:
                plan.nodes[index] = candidate
                break
        return candidate

    @staticmethod
    def _apply_taint_guard(plan: TaskPlan) -> None:
        """Require approval for a side effect ordered after external content."""
        seen_external = False
        for node in plan.nodes:
            if node.capability in UNTRUSTED_SOURCES:
                seen_external = True
            elif seen_external and node.capability in SIDE_EFFECTS:
                node.metadata["taint_requires_confirmation"] = True

    @staticmethod
    def _mark_not_started(node: PlanNode, context: NodeContext) -> None:
        node.attempts -= 1
        node.status = NodeStatus.CANCELLED if context.cancel.is_set() else NodeStatus.PAUSED
        node.error = "plan cancelled" if context.cancel.is_set() else "node not started"

    def _has_runnable(self, plan: TaskPlan) -> bool:
        return any(node.status is NodeStatus.PENDING for node in plan.nodes)

    def _skip_blocked(self, plan: TaskPlan) -> bool:
        changed = False
        by_id = plan.node_map()
        for node in plan.nodes:
            if node.status is not NodeStatus.PENDING:
                continue
            if plan.accepts_failed_dependencies(node):
                continue
            deps = [by_id.get(item) for item in node.depends_on]
            if any(dep is not None and dep.status in (
                    NodeStatus.FAILED, NodeStatus.SKIPPED,
                    NodeStatus.CANCELLED) for dep in deps):
                node.status = NodeStatus.SKIPPED
                node.error = "dependency failed or cancelled"
                changed = True
        return changed

    @staticmethod
    def _cancel_pending(plan: TaskPlan) -> None:
        for node in plan.nodes:
            if node.status in (NodeStatus.PENDING, NodeStatus.READY):
                node.status = NodeStatus.CANCELLED
                node.error = "plan cancelled"

    @staticmethod
    def _plan_seconds(plan: TaskPlan) -> float:
        if plan.answer_contract:
            # Admission is bounded, but one timed read must not use up the
            # entire contract's validation phase or a queued read's budget.
            return sum(node.budget.max_seconds for node in plan.nodes)
        return max((node.budget.max_seconds for node in plan.nodes), default=120.0)

    @staticmethod
    def _metrics(plan: TaskPlan) -> dict[str, Any]:
        counts: dict[str, int] = {}
        for node in plan.nodes:
            key = node.status.value if isinstance(node.status, NodeStatus) else str(node.status)
            counts[key] = counts.get(key, 0) + 1
        return {"nodes": len(plan.nodes), "statuses": counts,
                "attempts": sum(node.attempts for node in plan.nodes)}

    @staticmethod
    def _checkpoint(checkpoint: Checkpoint | None, run: PlanRun) -> None:
        if checkpoint is None:
            return
        try:
            checkpoint(run)
        except Exception as error:
            raise PlanCheckpointError(run.plan.plan_id) from error
