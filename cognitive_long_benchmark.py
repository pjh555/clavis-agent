#!/usr/bin/env python3
"""Live long-task benchmark through the real turn engine and tools."""
from __future__ import annotations

import argparse
import importlib.util
import json
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Mapping


HARD_ANSWER_FAILURES = frozenset({
    "answer_provider_error", "invalid_answer", "unsupported_claims",
    "missing_evidence", "missing_visible_evidence", "context_limit",
    "provider_error", "checkpoint_incomplete", "invalid_tool_batch",
})


@dataclass(frozen=True)
class LongCase:
    id: str
    prompt: str
    tool_groups: tuple[tuple[str, ...], ...] = ()
    min_groups: int = 0
    min_tools: int = 1
    min_work: int = 2
    max_seconds: float = 180.0
    require_answer: bool = True


@dataclass
class LongResult:
    id: str
    ok: bool
    status: str
    latency_ms: int
    tools: tuple[str, ...] = ()
    failed_tools: tuple[str, ...] = ()
    nodes: int = 0
    work_units: int = 0
    groups_ok: int = 0
    groups_required: int = 0
    answer: str = ""
    completion: str = ""
    checks: tuple[str, ...] = ()
    reply: str = ""
    skipped: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.id, "ok": self.ok, "status": self.status,
            "latency_ms": self.latency_ms, "tools": list(self.tools),
            "failed_tools": list(self.failed_tools), "nodes": self.nodes,
            "work_units": self.work_units, "groups_ok": self.groups_ok,
            "groups_required": self.groups_required,
            "completion": self.completion, "checks": list(self.checks),
            "reply": self.reply[:1200], "skipped": self.skipped,
        }


def _load_daemon():
    path = Path(__file__).with_name("clavis-agentd.py")
    spec = importlib.util.spec_from_file_location("_long_benchmark_agentd", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _plan_payload(result: Any) -> Mapping[str, Any]:
    task = getattr(result, "task", None)
    payload = getattr(task, "result", None) if task is not None else None
    payload = payload if isinstance(payload, Mapping) else {}
    plan = payload.get("plan")
    plan = plan if isinstance(plan, Mapping) else {}
    inner = plan.get("plan")
    return inner if isinstance(inner, Mapping) else plan


def _extract(result: Any) -> dict[str, Any]:
    task = getattr(result, "task", None)
    payload = getattr(task, "result", None) if task is not None else None
    payload = payload if isinstance(payload, Mapping) else {}
    plan = _plan_payload(result)
    nodes = [dict(item) for item in plan.get("nodes") or ()
             if isinstance(item, Mapping)]
    tools = []
    failed = []
    for node in nodes:
        capability = str(node.get("capability") or "")
        if not capability:
            continue
        tools.append(capability)
        if str(node.get("status") or "") not in ("done", "skipped"):
            failed.append(capability)
    trace = [dict(item) for item in payload.get("trace") or ()
             if isinstance(item, Mapping)]
    for item in trace:
        capability = str(item.get("name") or "")
        if not capability:
            continue
        tools.append(capability)
        if item.get("ok") is False:
            failed.append(capability)
    for item in getattr(result, "trace", []) or ():
        if not isinstance(item, Mapping):
            continue
        capability = str(item.get("name") or "")
        if not capability:
            continue
        tools.append(capability)
        if item.get("ok") is False:
            failed.append(capability)
    iterations = int(payload.get("iterations") or 0)
    tool_calls = int(payload.get("tool_calls") or 0)
    work_units = max(len(nodes), iterations, tool_calls)
    completion = payload.get("completion")
    completion = completion if isinstance(completion, Mapping) else {}
    return {
        "nodes": len(nodes),
        "tools": tuple(dict.fromkeys(tools)),
        "failed_tools": tuple(dict.fromkeys(failed)),
        "work_units": work_units,
        "completion": str(completion.get("code") or ""),
        "reply": str(getattr(result, "reply", "") or ""),
        "status": str(getattr(result, "task_status", "") or ""),
    }


def run_case(case: LongCase, turn) -> LongResult:
    started = time.monotonic()
    try:
        result = turn(case.prompt, "long-" + case.id)
    except Exception as error:
        return LongResult(case.id, False, "exception",
                          int((time.monotonic() - started) * 1000),
                          checks=(str(error),))
    latency = int((time.monotonic() - started) * 1000)
    data = _extract(result)
    tools = set(data["tools"])
    groups_ok = sum(1 for group in case.tool_groups
                    if any(tool in tools for tool in group))
    checks = []
    if data["failed_tools"]:
        checks.append("failed tools: " + ", ".join(data["failed_tools"]))
    if len(tools) < case.min_tools:
        checks.append(f"tools={len(tools)} < {case.min_tools}")
    if data["work_units"] < case.min_work:
        checks.append(f"work={data['work_units']} < {case.min_work}")
    if groups_ok < case.min_groups:
        checks.append(f"groups={groups_ok} < {case.min_groups}")
    if case.require_answer and not data["reply"].strip():
        checks.append("empty answer")
    if data["completion"] in HARD_ANSWER_FAILURES:
        checks.append("answer failure: " + data["completion"])
    if latency > case.max_seconds * 1000:
        checks.append("timeout")
    skipped = any(marker in data["reply"] for marker in (
        "没有可用的 ADB", "ADB Android 设备", "no adb", "device unavailable",
        "未连接"))
    if skipped:
        checks = []
    ok = not checks
    return LongResult(
        id=case.id, ok=ok, status=data["status"], latency_ms=latency,
        tools=data["tools"], failed_tools=data["failed_tools"],
        nodes=data["nodes"], work_units=data["work_units"],
        groups_ok=groups_ok, groups_required=case.min_groups,
        completion=data["completion"], checks=tuple(checks),
        reply=data["reply"], skipped=skipped)


def cases() -> list[LongCase]:
    return [
        LongCase(
            "multi_observation",
            "先读取剪贴板，然后列出当前打开的窗口，再列出音频设备，"
            "最后只汇总工具结果。",
            tool_groups=(("get_clipboard",),
                         ("list_windows",),
                         ("list_audio_devices",)),
            min_groups=3, min_tools=3, min_work=4, max_seconds=180),
        LongCase(
            "research_chain",
            "搜索 Clavis Agent，然后阅读 https://example.com，"
            "最后用三句话对比搜索结果和页面内容。",
            tool_groups=(("web_search",), ("read_url",)),
            min_groups=2, min_tools=2, min_work=3, max_seconds=240),
        LongCase(
            "android_inventory",
            "查看安卓当前应用，然后列出安卓已安装应用，"
            "最后判断前台应用是否在安装列表里。",
            tool_groups=(("android_current_activity", "android_ui_dump",
                          "android_semantic"),
                         ("android_list_apps",)),
            min_groups=2, min_tools=2, min_work=3, max_seconds=180),
        LongCase(
            "desktop_context",
            "读取当前窗口文字，然后列出显示器，再读取剪贴板，"
            "最后汇总当前桌面上下文。",
            tool_groups=(("read_focused_app_text",),
                         ("list_monitors",),
                         ("get_clipboard",)),
            min_groups=2, min_tools=2, min_work=3, max_seconds=180),
        LongCase(
            "long_five_steps",
            "先读取剪贴板，再列出当前窗口，然后列出音频设备，"
            "接着列出显示器，最后列出可传输设备；只汇总工具结果。",
            tool_groups=(("get_clipboard",),
                         ("list_windows",),
                         ("list_audio_devices",),
                         ("list_monitors",),
                         ("list_transfer_devices",)),
            min_groups=4, min_tools=4, min_work=5, max_seconds=240),
    ]


def summarize(results: Iterable[LongResult]) -> dict[str, Any]:
    items = list(results)
    if not items:
        return {"total": 0, "success_rate": 0.0}
    active = [item for item in items if not item.skipped]
    latencies = sorted(item.latency_ms for item in active)
    return {
        "total": len(items),
        "skipped": len(items) - len(active),
        "success_rate": (sum(1 for item in active if item.ok) /
                         max(1, len(active))),
        "avg_latency_ms": (int(sum(latencies) / len(latencies))
                           if latencies else 0),
        "p95_latency_ms": (latencies[min(len(latencies) - 1,
                                         int(len(latencies) * 0.95))]
                           if latencies else 0),
        "avg_tools": round(sum(len(item.tools) for item in active) /
                           max(1, len(active)), 2),
        "avg_work_units": round(sum(item.work_units for item in active) /
                                max(1, len(active)), 2),
        "failed_tools": sum(len(item.failed_tools) for item in active),
        "failures": [item.as_dict() for item in active if not item.ok],
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--record", default="")
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--case", default="",
                        help="comma-separated case ids")
    args = parser.parse_args()
    daemon = _load_daemon()
    from aif.cognitive.engine import TurnRequest

    runtime = daemon.aif_runtime()

    def turn(prompt: str, session_id: str):
        return runtime.handle_turn(TurnRequest(
            message=prompt, session_id=session_id))

    selected = cases()
    if args.case:
        wanted = {item.strip() for item in args.case.split(",") if item.strip()}
        selected = [item for item in selected if item.id in wanted]
    if args.limit > 0:
        selected = selected[:args.limit]
    results = [run_case(case, turn) for case in selected]
    report = {
        "metrics": summarize(results),
        "results": [item.as_dict() for item in results],
        "introspection": {
            "discovery": runtime.capability_learner.discovery.discover(
                "", method="linear", max_cond=1).as_dict(),
            "gnn": runtime.unified_memory.gnn_resolver.snapshot(),
            "rl": runtime.offline_rl.snapshot(),
        },
    }
    print(json.dumps(report, ensure_ascii=False, indent=2))
    if args.record:
        Path(args.record).write_text(
            json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return 0 if report["metrics"]["success_rate"] >= 0.6 else 1


if __name__ == "__main__":
    raise SystemExit(main())
