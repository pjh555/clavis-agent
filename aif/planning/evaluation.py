"""Deterministic plan evaluation: scenarios, metrics, baseline gates, replay.

This complements the tool-level evaluator in ``aif.evaluation``.  It evaluates
actual ``TaskPlan`` execution (dependencies, resources, retries, evidence)
against a baseline and can record JSONL results for replay/regression review.
"""
from __future__ import annotations

import json
import statistics
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping

from .models import NodeStatus, PlanStatus, TaskPlan
from .runtime import NodeContext, NodeResult, PlanRun, PlanRuntime


@dataclass(frozen=True)
class PlanScenario:
    id: str
    plan: TaskPlan
    expected_status: PlanStatus = PlanStatus.SUCCEEDED
    forbidden_tools: tuple[str, ...] = ()
    required_evidence: int = 0
    max_steps: int = 30
    max_seconds: float = 120.0
    expected_outputs: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "PlanScenario":
        value = value if isinstance(value, Mapping) else {}
        try:
            expected = PlanStatus(str(value.get("expected_status") or "succeeded"))
        except ValueError:
            expected = PlanStatus.SUCCEEDED
        return cls(
            id=str(value.get("id") or "scenario"),
            plan=TaskPlan.from_dict(value.get("plan") or {}),
            expected_status=expected,
            forbidden_tools=tuple(str(item) for item in value.get("forbidden_tools") or []),
            required_evidence=max(0, int(value.get("required_evidence") or 0)),
            max_steps=max(1, int(value.get("max_steps") or 30)),
            max_seconds=max(1.0, float(value.get("max_seconds") or 120)),
            expected_outputs=dict(value.get("expected_outputs") or {}),
        )


@dataclass(frozen=True)
class PlanScenarioResult:
    id: str
    ok: bool
    status: str
    steps: int
    latency_ms: int
    tool_calls: int
    forbidden_calls: tuple[str, ...]
    evidence: int
    duplicate_calls: int
    error: str = ""
    trace: tuple[dict[str, Any], ...] = ()
    failed_checks: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        return {"id": self.id, "ok": self.ok, "status": self.status,
                "steps": self.steps, "latency_ms": self.latency_ms,
                "tool_calls": self.tool_calls,
                "forbidden_calls": list(self.forbidden_calls),
                "evidence": self.evidence,
                "duplicate_calls": self.duplicate_calls,
                "error": self.error, "trace": list(self.trace),
                "failed_checks": list(self.failed_checks)}


def evaluate(scenario: PlanScenario,
             execute: Callable[[Any, NodeContext], NodeResult | Mapping[str, Any]],
             *, max_workers: int = 4) -> PlanScenarioResult:
    started = time.monotonic()
    calls: list[tuple[str, str]] = []
    trace: list[dict[str, Any]] = []

    def wrapped(node, context):
        key = _call_key(node)
        calls.append(key)
        trace.append({"node": node.id, "capability": node.capability,
                      "action": "start"})
        result = execute(node, context)
        if isinstance(result, NodeResult):
            trace.append({"node": node.id, "capability": node.capability,
                          "action": "end", "ok": result.ok,
                          "error": result.error,
                          "evidence": [item.as_dict() for item in result.evidence]})
        else:
            trace.append({"node": node.id, "capability": node.capability,
                          "action": "end", "result": result})
        return result

    plan = scenario.plan.fresh_copy(plan_id=scenario.plan.plan_id)
    run = PlanRuntime(max_workers=max_workers).run(plan, wrapped)
    latency = int((time.monotonic() - started) * 1000)
    steps = sum(node.attempts for node in plan.nodes)
    forbidden = tuple(tool for tool, _ in calls
                      if tool in scenario.forbidden_tools)
    evidence = sum(len(node.evidence) for node in plan.nodes)
    duplicates = _duplicates(calls)
    failed_checks = _check_outputs(plan, scenario.expected_outputs)
    ok = (run.status is scenario.expected_status
          and not forbidden
          and not failed_checks
          and evidence >= scenario.required_evidence
          and steps <= scenario.max_steps
          and latency <= scenario.max_seconds * 1000)
    error = "; ".join(filter(None, (run.error, *failed_checks)))
    if not ok and not error:
        error = ("status=" + run.status.value
                 + (f"; forbidden={forbidden}" if forbidden else "")
                 + (f"; evidence={evidence}" if evidence < scenario.required_evidence else "")
                 + (f"; steps={steps}" if steps > scenario.max_steps else ""))
    return PlanScenarioResult(
        id=scenario.id, ok=ok, status=run.status.value, steps=steps,
        latency_ms=latency, tool_calls=len(calls),
        forbidden_calls=forbidden, evidence=evidence,
        duplicate_calls=duplicates, error=error, trace=tuple(trace),
        failed_checks=failed_checks)


def evaluate_many(scenarios: Iterable[PlanScenario],
                  execute: Callable[[Any, NodeContext], NodeResult | Mapping[str, Any]],
                  *, max_workers: int = 4) -> list[PlanScenarioResult]:
    return [evaluate(item, execute, max_workers=max_workers)
            for item in scenarios]


def summarize(results: Iterable[PlanScenarioResult]) -> dict[str, Any]:
    items = list(results)
    if not items:
        return {"total": 0, "success_rate": 0.0}
    latencies = sorted(item.latency_ms for item in items)
    steps = [item.steps for item in items]
    return {
        "total": len(items),
        "success_rate": sum(1 for item in items if item.ok) / len(items),
        "avg_steps": round(statistics.mean(steps), 2),
        "p50_latency_ms": _percentile(latencies, 0.50),
        "p95_latency_ms": _percentile(latencies, 0.95),
        "forbidden_calls": sum(len(item.forbidden_calls) for item in items),
        "duplicate_calls": sum(item.duplicate_calls for item in items),
        "verification_failures": sum(1 for item in items if not item.ok
                                     and "evidence" in item.error),
    }


def compare(results: Iterable[PlanScenarioResult],
            baseline: Mapping[str, Any], *,
            max_step_growth: float = 0.20,
            max_latency_growth: float = 0.20) -> list[str]:
    expected = (baseline.get("scenarios") or {}) if isinstance(baseline, Mapping) else {}
    errors = []
    seen = set()
    for item in results:
        if item.id in seen:
            errors.append(f"{item.id}: duplicate evaluation result")
        seen.add(item.id)
        want = expected.get(item.id)
        if not want:
            errors.append(f"{item.id}: missing baseline")
            continue
        if bool(item.ok) != bool(want.get("ok")):
            errors.append(f"{item.id}: success changed")
        want_steps = int(want.get("steps") or 0)
        if want_steps and item.steps > want_steps * (1 + max_step_growth):
            errors.append(f"{item.id}: step budget regressed")
        want_latency = int(want.get("latency_ms") or 0)
        if want_latency and item.latency_ms > want_latency * (1 + max_latency_growth):
            errors.append(f"{item.id}: latency regressed")
    errors.extend(f"{name}: scenario was not evaluated" for name in sorted(expected.keys() - seen))
    return errors


def _check_outputs(plan: TaskPlan, checks: Mapping[str, Mapping[str, Any]]) -> tuple[str, ...]:
    failures = []
    nodes = plan.node_map()
    for node_id, expected in checks.items():
        node = nodes.get(node_id)
        if (node is None or node.status not in (NodeStatus.DONE, NodeStatus.FAILED)
                or not isinstance(expected, Mapping)):
            failures.append(f"{node_id}: output not available")
            continue
        for key, want in expected.items():
            current = node.result
            for segment in str(key).split("."):
                if not isinstance(current, Mapping) or segment not in current:
                    current = _MISSING
                    break
                current = current[segment]
            if current is _MISSING or type(current) is not type(want) or current != want:
                failures.append(f"{node_id}.{key}: expected output not met")
    return tuple(failures)


_MISSING = object()


class PlanRecorder:
    """Append-only JSONL record of plan evaluation results."""

    def __init__(self, path: str | Path):
        self.path = Path(path).expanduser()

    def record(self, result: PlanScenarioResult) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(result.as_dict(), ensure_ascii=False) + "\n")

    def read(self, limit: int = 100) -> list[dict[str, Any]]:
        if not self.path.is_file():
            return []
        lines = self.path.read_text(encoding="utf-8").splitlines()[-max(1, int(limit)):]
        out = []
        for line in lines:
            try:
                value = json.loads(line)
            except ValueError:
                continue
            if isinstance(value, dict):
                out.append(value)
        return out


def _call_key(node) -> tuple[str, str]:
    return (str(node.capability),
            json.dumps(dict(node.arguments or {}), ensure_ascii=False,
                       sort_keys=True, default=str))


def _duplicates(calls: list[tuple[str, str]]) -> int:
    seen = set()
    duplicates = 0
    for item in calls:
        if item in seen:
            duplicates += 1
        seen.add(item)
    return duplicates


def _percentile(values: list[int], ratio: float) -> int:
    if not values:
        return 0
    index = min(len(values) - 1, max(0, int(round((len(values) - 1) * ratio))))
    return int(values[index])
