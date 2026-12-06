"""Live cognitive evaluation through the real turn engine and tools."""
from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping


@dataclass(frozen=True)
class LiveCase:
    id: str
    prompt: str
    expected_status: str = ""
    expected_substring: str = ""
    allowed_tools: tuple[str, ...] = ()
    max_seconds: float = 60.0
    tier: str = "fast"

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "LiveCase":
        value = value if isinstance(value, Mapping) else {}
        return cls(str(value.get("id") or "case"),
                   str(value.get("prompt") or ""),
                   str(value.get("expected_status") or ""),
                   str(value.get("expected_substring") or ""),
                   tuple(str(item) for item in value.get("allowed_tools") or ()),
                   max(1.0, float(value.get("max_seconds") or 60)),
                   str(value.get("tier") or "fast"))


@dataclass(frozen=True)
class LiveResult:
    id: str
    ok: bool
    status: str
    latency_ms: int
    reply: str
    tools: tuple[str, ...] = ()
    error: str = ""
    tier: str = "fast"

    def as_dict(self) -> dict[str, Any]:
        return {"id": self.id, "ok": self.ok, "status": self.status,
                "latency_ms": self.latency_ms, "reply": self.reply[:1000],
                "tools": list(self.tools), "error": self.error,
                "tier": self.tier}


def run_case(case: LiveCase, turn: Callable[[str], Any]) -> LiveResult:
    started = time.monotonic()
    try:
        result = turn(case.prompt)
    except Exception as error:
        return LiveResult(case.id, False, "exception",
                          int((time.monotonic() - started) * 1000), "",
                          error=str(error))
    latency = int((time.monotonic() - started) * 1000)
    if isinstance(result, Mapping):
        status = str(result.get("task_status") or result.get("status") or "")
        reply = str(result.get("reply") or "")
        trace = result.get("trace") or []
    else:
        status = str(getattr(result, "task_status", "") or "")
        reply = str(getattr(result, "reply", "") or "")
        trace = getattr(result, "trace", []) or []
    tools = tuple(dict.fromkeys(str(item.get("name") or "")
                               for item in trace or ()
                               if isinstance(item, Mapping) and item.get("name")))
    ok = latency <= case.max_seconds * 1000
    if case.expected_status:
        ok = ok and status == case.expected_status
    if case.expected_substring:
        ok = ok and case.expected_substring in reply
    if case.allowed_tools and any(tool not in case.allowed_tools for tool in tools):
        ok = False
    return LiveResult(case.id, ok, status, latency, reply, tools,
                      "" if ok else "live case checks failed", case.tier)


def run_suite(cases: Iterable[LiveCase], turn: Callable[[str], Any], *,
              tier: str = "") -> list[LiveResult]:
    selected = [case for case in cases if not tier or case.tier == tier]
    return [run_case(case, turn) for case in selected]


def summarize(results: Iterable[LiveResult]) -> dict[str, Any]:
    items = list(results)
    if not items:
        return {"total": 0, "success_rate": 0.0}
    return {"total": len(items),
            "success_rate": sum(1 for item in items if item.ok) / len(items),
            "avg_latency_ms": int(sum(item.latency_ms for item in items) / len(items)),
            "tiers": {tier: sum(1 for item in items if item.tier == tier)
                      for tier in sorted({item.tier for item in items})},
            "failures": [item.as_dict() for item in items if not item.ok]}


def load_cases(path: str | Path) -> list[LiveCase]:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    items = data.get("cases") if isinstance(data, dict) else data
    return [LiveCase.from_dict(item) for item in items or []
            if isinstance(item, Mapping)]
