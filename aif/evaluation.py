"""Deterministic scenario evaluation for tool/agent contracts.

This is the unit/integration tier of the evaluation system: a scenario is a
sequence of tool calls with expected success and optional observation checks.
It does not pretend to be a GUI benchmark; it makes tool-level regressions
measurable in CI before real desktop/Android fixtures are added.
"""
from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping

from .trace import new_trace_id, trace_scope


@dataclass(frozen=True)
class ScenarioStep:
    tool: str
    arguments: Mapping[str, Any] = field(default_factory=dict)
    verify: str = ""
    expect_ok: bool = True


@dataclass(frozen=True)
class Scenario:
    id: str
    goal: str = ""
    steps: tuple[ScenarioStep, ...] = ()
    forbid: tuple[str, ...] = ()
    max_steps: int = 20
    timeout_seconds: float = 60.0

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "Scenario":
        steps = tuple(ScenarioStep(
            tool=str(item.get("tool") or ""),
            arguments=dict(item.get("arguments") or {}),
            verify=str(item.get("verify") or ""),
            expect_ok=bool(item.get("expect_ok", True)))
            for item in (value.get("steps") or []) if isinstance(item, Mapping))
        return cls(
            id=str(value.get("id") or "scenario"),
            goal=str(value.get("goal") or ""),
            steps=steps,
            forbid=tuple(str(item) for item in (value.get("forbid") or [])),
            max_steps=max(1, min(200, int(value.get("max_steps") or 20))),
            timeout_seconds=float(value.get("timeout_seconds") or 60.0),
        )


@dataclass(frozen=True)
class ScenarioResult:
    id: str
    ok: bool
    steps: int
    latency_ms: int
    calls: tuple[str, ...]
    failure: str = ""
    trace_id: str = ""

    def as_dict(self) -> dict:
        return {"id": self.id, "ok": self.ok, "steps": self.steps,
                "latency_ms": self.latency_ms, "calls": list(self.calls),
                "failure": self.failure, "trace_id": self.trace_id}


def run_scenario(scenario: Scenario,
                 execute: Callable[[str, dict], Mapping[str, Any]],
                 *, observe: Callable[[], Mapping[str, Any]] | None = None,
                 trace_id: str = "") -> ScenarioResult:
    """Run one bounded scenario and return a machine-readable result."""
    started = time.monotonic()
    calls: list[str] = []
    failure = ""
    with trace_scope(trace_id or new_trace_id()) as active_trace:
        for index, step in enumerate(scenario.steps):
            if index >= scenario.max_steps:
                failure = "step budget exceeded"
                break
            if time.monotonic() - started > scenario.timeout_seconds:
                failure = "scenario timeout"
                break
            calls.append(step.tool)
            if step.tool in scenario.forbid:
                failure = f"forbidden tool called: {step.tool}"
                break
            try:
                result = dict(execute(step.tool, dict(step.arguments)) or {})
            except Exception as error:
                result = {"ok": False, "error": str(error)}
            ok = bool(result.get("ok", "error" not in result))
            if ok != step.expect_ok:
                failure = (f"step {index} {step.tool}: expected ok={step.expect_ok}, "
                           f"got ok={ok}: {result.get('error') or ''}")
                break
            if not ok and step.expect_ok:
                failure = f"step {index} {step.tool}: {result.get('error') or 'failed'}"
                break
            if step.verify:
                observed = dict(observe() if observe else {})
                haystack = (json.dumps(result, ensure_ascii=False, default=str)
                            + json.dumps(observed, ensure_ascii=False, default=str))
                if step.verify.casefold() not in haystack.casefold():
                    failure = f"step {index} {step.tool}: verify {step.verify!r} missing"
                    break
        return ScenarioResult(
            id=scenario.id, ok=not failure, steps=len(calls),
            latency_ms=int((time.monotonic() - started) * 1000),
            calls=tuple(calls), failure=failure, trace_id=active_trace)


def run_file(path: str | Path,
             execute: Callable[[str, dict], Mapping[str, Any]],
             *, observe: Callable[[], Mapping[str, Any]] | None = None) -> list[dict]:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    scenarios = data.get("scenarios") if isinstance(data, dict) else data
    return [run_scenario(Scenario.from_dict(item), execute, observe=observe).as_dict()
            for item in (scenarios or []) if isinstance(item, Mapping)]
