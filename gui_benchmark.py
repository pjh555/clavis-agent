#!/usr/bin/env python3
"""Run the GUI benchmark against the local Clavis agent."""
from __future__ import annotations

import argparse
import importlib.util
import json
import time
from pathlib import Path

from aif.gui_benchmark import load_cases, run_suite, summarize


def _load_daemon():
    path = Path(__file__).with_name("clavis-agentd.py")
    spec = importlib.util.spec_from_file_location("_gui_benchmark_agentd", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--file", default="evals/gui_scenarios.json")
    parser.add_argument("--allow-actions", action="store_true",
                        help="also execute cases not marked safe")
    parser.add_argument("--record", default="")
    args = parser.parse_args()
    daemon = _load_daemon()
    config = daemon.load_config()
    cases = load_cases(Path(args.file))

    def execute(case):
        started = time.time()
        result = daemon._execute_tool(
            "app_task", {"goal": case.goal, "backend": case.backend,
                         "max_steps": case.max_steps}, config)
        output = {"ok": bool(result.get("ok")),
                  "status": str(result.get("status") or (
                      "executed" if result.get("ok") else "failed")),
                  "steps": result.get("steps") or [],
                  "error": result.get("error") or "",
                  "elapsed_ms": int((time.time() - started) * 1000)}
        return output

    results = run_suite(cases, execute, allow_actions=args.allow_actions)
    report = {"metrics": summarize(results),
              "results": [item.as_dict() for item in results]}
    print(json.dumps(report, ensure_ascii=False, indent=2))
    if args.record:
        Path(args.record).write_text(
            json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return 0 if report["metrics"]["success_rate"] >= 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
