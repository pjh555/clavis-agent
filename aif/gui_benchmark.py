"""Real-device GUI task benchmark harness.

Unit tests prove contracts; this harness measures actual app tasks.  Execution
is injected so callers can use the daemon, a test double, or a recorded replay.
"""
from __future__ import annotations

import json
import statistics
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping


@dataclass(frozen=True)
class GuiCase:
    id: str
    goal: str
    app: str = ""
    backend: str = "android"
    max_seconds: float = 60.0
    max_steps: int = 6
    allow_approval: bool = False
    safe: bool = False
    expected_status: str = "executed"
    tags: tuple[str, ...] = ()

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "GuiCase":
        value = value if isinstance(value, Mapping) else {}
        return cls(
            id=str(value.get("id") or "case"),
            goal=str(value.get("goal") or ""),
            app=str(value.get("app") or ""),
            backend=str(value.get("backend") or "android"),
            max_seconds=max(1.0, float(value.get("max_seconds") or 60)),
            max_steps=max(1, int(value.get("max_steps") or 6)),
            allow_approval=bool(value.get("allow_approval")),
            safe=bool(value.get("safe")),
            expected_status=str(value.get("expected_status") or "executed"),
            tags=tuple(str(item) for item in value.get("tags") or []),
        )


@dataclass(frozen=True)
class GuiResult:
    id: str
    ok: bool
    status: str
    latency_ms: int
    steps: int
    error: str = ""
    skipped: bool = False
    result: Mapping[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {"id": self.id, "ok": self.ok, "status": self.status,
                "latency_ms": self.latency_ms, "steps": self.steps,
                "error": self.error, "skipped": self.skipped,
                "result": dict(self.result)}


def load_cases(path: str | Path) -> list[GuiCase]:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    items = data.get("cases") if isinstance(data, dict) else data
    return [GuiCase.from_dict(item) for item in items or []
            if isinstance(item, Mapping)]


def run_case(case: GuiCase, execute: Callable[[GuiCase], Mapping[str, Any]],
             *, allow_actions: bool = False) -> GuiResult:
    if not allow_actions and not case.safe:
        return GuiResult(case.id, False, "skipped", 0, 0,
                         "未显式允许执行非安全用例", skipped=True)
    started = time.monotonic()
    try:
        result = dict(execute(case) or {})
    except Exception as error:
        return GuiResult(case.id, False, "failed",
                         int((time.monotonic() - started) * 1000), 0,
                         str(error), result={})
    latency = int((time.monotonic() - started) * 1000)
    status = str(result.get("status") or ("executed" if result.get("ok")
                                         else "failed"))
    steps = len([item for item in result.get("steps") or []
                 if isinstance(item, Mapping)])
    ok = (bool(result.get("ok")) and status == case.expected_status
          and latency <= case.max_seconds * 1000)
    if status == "approval" and case.allow_approval:
        ok = True
    error = str(result.get("error") or "")
    if not ok and not error:
        error = ("unexpected status " + status
                 if status != case.expected_status else "task did not succeed")
    return GuiResult(case.id, ok, status, latency, steps, error, result=result)


def run_suite(cases: Iterable[GuiCase],
              execute: Callable[[GuiCase], Mapping[str, Any]], *,
              allow_actions: bool = False) -> list[GuiResult]:
    return [run_case(case, execute, allow_actions=allow_actions)
            for case in cases]


def summarize(results: Iterable[GuiResult]) -> dict[str, Any]:
    items = [item for item in results if not item.skipped]
    if not items:
        return {"total": 0, "success_rate": 0.0, "p50_latency_ms": 0,
                "p95_latency_ms": 0, "approval_rate": 0.0}
    latencies = sorted(item.latency_ms for item in items)
    return {
        "total": len(items),
        "success_rate": sum(1 for item in items if item.ok) / len(items),
        "p50_latency_ms": _percentile(latencies, 0.50),
        "p95_latency_ms": _percentile(latencies, 0.95),
        "approval_rate": sum(1 for item in items
                             if item.status == "approval") / len(items),
        "avg_steps": round(statistics.mean(item.steps for item in items), 2),
        "failures": [item.as_dict() for item in items if not item.ok],
    }


def _percentile(values: list[int], ratio: float) -> int:
    if not values:
        return 0
    index = min(len(values) - 1, max(0, int(round(ratio * (len(values) - 1)))))
    return int(values[index])
