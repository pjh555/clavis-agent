#!/usr/bin/env python3
"""Run the live cognitive benchmark through the real turn engine."""
from __future__ import annotations

import argparse
import importlib.util
import json
from pathlib import Path

from aif.cognitive.live_evaluation import load_cases, run_suite, summarize


def _load_daemon():
    path = Path(__file__).with_name("clavis-agentd.py")
    spec = importlib.util.spec_from_file_location("_live_benchmark_agentd", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--file", default="evals/cognitive_live_scenarios.json")
    parser.add_argument("--record", default="")
    parser.add_argument("--tier", default="fast",
                        choices=("fast", "slow", "all"))
    parser.add_argument("--limit", type=int, default=0)
    args = parser.parse_args()
    daemon = _load_daemon()
    from aif.cognitive.engine import TurnRequest
    runtime = daemon.aif_runtime()
    cases = load_cases(Path(args.file))

    def turn(prompt: str):
        result = runtime.handle_turn(TurnRequest(message=prompt))
        return {"task_status": result.task_status, "reply": result.reply,
                "trace": result.trace}

    if args.limit > 0:
        cases = cases[:args.limit]
    if args.tier != "all":
        cases = [case for case in cases if case.tier == args.tier]
    results = run_suite(cases, turn)
    report = {"metrics": summarize(results),
              "results": [item.as_dict() for item in results]}
    print(json.dumps(report, ensure_ascii=False, indent=2))
    if args.record:
        Path(args.record).write_text(
            json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return 0 if report["metrics"]["success_rate"] >= 0.5 else 1


if __name__ == "__main__":
    raise SystemExit(main())
