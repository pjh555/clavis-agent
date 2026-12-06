#!/usr/bin/env python3
"""Probe the agent's intelligence surfaces after long-task execution."""
from __future__ import annotations

import argparse
import importlib.util
import json
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Mapping


@dataclass
class ProbeResult:
    id: str
    ok: bool
    latency_ms: int
    detail: str = ""
    checks: tuple[str, ...] = ()
    skipped: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {"id": self.id, "ok": self.ok,
                "latency_ms": self.latency_ms, "detail": self.detail,
                "checks": list(self.checks), "skipped": self.skipped}


def _load_daemon():
    path = Path(__file__).with_name("clavis-agentd.py")
    spec = importlib.util.spec_from_file_location("_intel_benchmark_agentd", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _tools(result: Any) -> list[str]:
    task = getattr(result, "task", None)
    payload = getattr(task, "result", None) if task is not None else None
    payload = payload if isinstance(payload, Mapping) else {}
    plan = payload.get("plan") if isinstance(payload.get("plan"), Mapping) else {}
    inner = plan.get("plan") if isinstance(plan.get("plan"), Mapping) else plan
    tools = [str(node.get("capability") or "")
             for node in (inner or {}).get("nodes") or ()
             if isinstance(node, Mapping) and node.get("capability")]
    tools.extend(str(item.get("name") or "")
                 for item in payload.get("trace") or ()
                 if isinstance(item, Mapping) and item.get("name"))
    tools.extend(str(item.get("name") or "")
                 for item in getattr(result, "trace", []) or ()
                 if isinstance(item, Mapping) and item.get("name"))
    return list(dict.fromkeys(tools))


def _turn(runtime: Any, prompt: str, session: str):
    from aif.cognitive.engine import TurnRequest
    return runtime.handle_turn(TurnRequest(message=prompt, session_id=session))


def probe_routing(runtime: Any) -> list[ProbeResult]:
    results = []
    cases = (
        ("routing_chat", "你好，介绍一下你能做什么", (), ""),
        ("routing_clarify", "处理一下", (), ""),
        ("routing_translate", "翻译 hello world", ("translate_text",), ""),
        ("routing_android", "查看安卓当前应用", ("android_current_activity",),
         "com."),
    )
    for name, prompt, wanted, needle in cases:
        started = time.monotonic()
        try:
            result = _turn(runtime, prompt, "intel-" + name)
            tools = _tools(result)
            reply = str(getattr(result, "reply", "") or "")
            checks = []
            if not reply.strip():
                checks.append("empty reply")
            if wanted and not any(item in tools for item in wanted):
                checks.append("missing tool " + ",".join(wanted))
            if needle and needle.casefold() not in reply.casefold():
                checks.append("missing text " + needle)
            skipped = (name == "routing_android" and any(
                marker in reply for marker in (
                    "没有可用的 ADB", "ADB Android 设备", "no adb",
                    "device unavailable", "未连接")))
            if skipped:
                checks = []
            results.append(ProbeResult(
                name, not checks, int((time.monotonic() - started) * 1000),
                reply[:240], tuple(checks), skipped))
        except Exception as error:
            results.append(ProbeResult(
                name, False, int((time.monotonic() - started) * 1000),
                str(error), (str(error),)))
    return results


def probe_memory_and_gnn(runtime: Any) -> list[ProbeResult]:
    results = []
    prompt = "列出当前打开的窗口"
    started = time.monotonic()
    first = _turn(runtime, prompt, "intel-memory")
    first_ms = int((time.monotonic() - started) * 1000)
    started = time.monotonic()
    second = _turn(runtime, prompt, "intel-memory")
    second_ms = int((time.monotonic() - started) * 1000)
    first_tools = _tools(first)
    second_tools = _tools(second)
    checks = []
    if "list_windows" not in first_tools:
        checks.append("first turn did not list windows")
    if "list_windows" not in second_tools:
        checks.append("second turn did not list windows")
    if second_ms > max(15000, int(first_ms * 1.8)):
        checks.append(f"second turn slower: {second_ms} vs {first_ms}")
    results.append(ProbeResult(
        "memory_reuse", not checks, second_ms,
        f"first={first_ms}ms second={second_ms}ms", tuple(checks)))

    started = time.monotonic()
    try:
        from aif.planning import PlanNode, PlanRun, PlanStatus, TaskPlan
        seed = TaskPlan("gnn-probe", prompt, [
            PlanNode("a", "list windows", capability="list_windows")])
        runtime.planning.memory.remember(seed, PlanRun(
            plan=seed, status=PlanStatus.SUCCEEDED,
            started_at=0.0, finished_at=1.0))
        resolution = runtime.unified_memory.resolve_goal(prompt)
        resolution_ok = bool(resolution.get("ok"))
        resolver = (resolution.get("resolution") or {}).get("resolver", "")
        winner = str(resolution.get("winner") or "")
        before = runtime.unified_memory.gnn_resolver.updates
        if resolution_ok and winner:
            runtime.unified_memory.observe_goal_outcome(prompt, winner, True)
        after = runtime.unified_memory.gnn_resolver.updates
        checks = []
        if not resolution_ok:
            checks.append("goal resolution failed")
        if resolver != "gnn-attention":
            checks.append("resolver=" + str(resolver))
        if after <= before:
            checks.append("GNN did not update")
        results.append(ProbeResult(
            "gnn_resolution", not checks,
            int((time.monotonic() - started) * 1000),
            f"winner={winner} resolver={resolver} updates={after}",
            tuple(checks)))
    except Exception as error:
        results.append(ProbeResult(
            "gnn_resolution", False,
            int((time.monotonic() - started) * 1000), str(error), (str(error),)))
    return results


def probe_learning(runtime: Any) -> list[ProbeResult]:
    results = []
    started = time.monotonic()
    try:
        snapshot = runtime.capability_learner.snapshot(50)
        names = [item for item in snapshot if int(item.get("samples") or 0) >= 3]
        chosen = names[0]["name"] if names else ""
        summary = (runtime.capability_learner.scm_summary(chosen)
                   if chosen else {"kernel": None, "kernel_samples": 0})
        checks = []
        if not chosen:
            checks.append("no capability with >=3 samples")
        elif summary.get("kernel") is None:
            checks.append("kernel SCM unavailable")
        elif int(summary.get("kernel_samples") or 0) < 3:
            checks.append("kernel samples < 3")
        results.append(ProbeResult(
            "kernel_scm", not checks,
            int((time.monotonic() - started) * 1000),
            f"capability={chosen} samples={summary.get('kernel_samples')}",
            tuple(checks)))
    except Exception as error:
        results.append(ProbeResult(
            "kernel_scm", False,
            int((time.monotonic() - started) * 1000), str(error), (str(error),)))

    started = time.monotonic()
    try:
        discovery = runtime.capability_learner.discovery.discover(
            "", method="linear", max_cond=1)
        checks = []
        if discovery.samples <= 0:
            checks.append("no causal samples")
        if len(discovery.variables) < 2:
            checks.append("fewer than two variables")
        results.append(ProbeResult(
            "causal_discovery", not checks,
            int((time.monotonic() - started) * 1000),
            f"samples={discovery.samples} variables={len(discovery.variables)} "
            f"edges={len(discovery.edges)}", tuple(checks)))
    except Exception as error:
        results.append(ProbeResult(
            "causal_discovery", False,
            int((time.monotonic() - started) * 1000), str(error), (str(error),)))

    started = time.monotonic()
    try:
        snapshot = runtime.offline_rl.snapshot()
        checks = []
        if snapshot.get("dueling") is not True:
            checks.append("dueling disabled")
        if snapshot.get("double") is not True:
            checks.append("double DQN disabled")
        if int(snapshot.get("updates") or 0) <= 0:
            checks.append("policy has no updates")
        results.append(ProbeResult(
            "rl_policy", not checks,
            int((time.monotonic() - started) * 1000),
            json.dumps(snapshot, ensure_ascii=False), tuple(checks)))
    except Exception as error:
        results.append(ProbeResult(
            "rl_policy", False,
            int((time.monotonic() - started) * 1000), str(error), (str(error),)))
    return results


def probe_recovery() -> list[ProbeResult]:
    started = time.monotonic()
    checks = []
    try:
        from aif.planning import PlanNode, PlanRuntime, TaskPlan
        from aif.runtime import _plan_node_recovery
        calls = []

        def execute(node, context):
            calls.append(node.capability)
            return {"ok": node.capability == "fallback",
                    "error": "primary failed"}

        plan = TaskPlan("recovery-probe", "recovery", [
            PlanNode("a", "primary", capability="primary",
                     metadata={"fallback_capability": "fallback"})])
        run = PlanRuntime(max_workers=1, recovery=_plan_node_recovery).run(
            plan, execute)
        if run.status.value != "succeeded":
            checks.append("status=" + run.status.value)
        if calls != ["primary", "fallback"]:
            checks.append("calls=" + repr(calls))
        return [ProbeResult(
            "plan_recovery", not checks,
            int((time.monotonic() - started) * 1000),
            f"calls={calls} status={run.status.value}", tuple(checks))]
    except Exception as error:
        return [ProbeResult(
            "plan_recovery", False,
            int((time.monotonic() - started) * 1000), str(error), (str(error),))]


def summarize(results: Iterable[ProbeResult]) -> dict[str, Any]:
    items = list(results)
    active = [item for item in items if not item.skipped]
    if not items:
        return {"total": 0, "success_rate": 0.0}
    return {"total": len(items), "skipped": len(items) - len(active),
            "success_rate": (sum(1 for item in active if item.ok) /
                             max(1, len(active))),
            "avg_latency_ms": int(sum(item.latency_ms for item in active) /
                                  max(1, len(active))),
            "failures": [item.as_dict() for item in active if not item.ok]}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--record", default="")
    args = parser.parse_args()
    daemon = _load_daemon()
    runtime = daemon.aif_runtime()
    results = []
    results.extend(probe_routing(runtime))
    results.extend(probe_memory_and_gnn(runtime))
    results.extend(probe_learning(runtime))
    results.extend(probe_recovery())
    report = {"metrics": summarize(results),
              "results": [item.as_dict() for item in results]}
    print(json.dumps(report, ensure_ascii=False, indent=2))
    if args.record:
        Path(args.record).write_text(
            json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return 0 if report["metrics"]["success_rate"] >= 0.7 else 1


if __name__ == "__main__":
    raise SystemExit(main())
