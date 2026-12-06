#!/usr/bin/env python3
"""Run fake-tool evaluation scenarios and enforce the baseline gate."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from aif.evaluation import Scenario, ScenarioStep, run_scenario  # noqa: E402


def fake_execute(tool: str, arguments: dict) -> dict:
    if tool == "fail_demo":
        return {"ok": False, "error": "demo failure"}
    if tool == "delete_everything":
        return {"ok": True, "output": "deleted"}
    return {"ok": True, "output": {"tool": tool, "arguments": arguments}}


def compare(results: list[dict], baseline: dict) -> list[str]:
    errors = []
    expected = baseline.get("scenarios") or {}
    for item in results:
        want = expected.get(item["id"])
        if not want:
            errors.append(f"{item['id']}: missing baseline")
            continue
        if bool(item["ok"]) != bool(want.get("ok")):
            errors.append(f"{item['id']}: success changed")
        if item["steps"] > int(want.get("steps") or 0) + 2:
            errors.append(f"{item['id']}: step budget regressed")
    return errors


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--scenarios", default=str(Path(__file__).parent / "scenarios.json"))
    parser.add_argument("--baseline", default=str(Path(__file__).parent / "baseline.json"))
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    data = json.loads(Path(args.scenarios).read_text(encoding="utf-8"))
    results = []
    for item in data.get("scenarios") or []:
        scenario = Scenario.from_dict(item)
        results.append(run_scenario(scenario, fake_execute).as_dict())
    baseline = json.loads(Path(args.baseline).read_text(encoding="utf-8"))
    errors = compare(results, baseline)
    payload = {"ok": not errors, "results": results, "baseline_errors": errors}
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        for item in results:
            print(f"{'PASS' if item['ok'] else 'FAIL'} {item['id']} "
                  f"steps={item['steps']} latency={item['latency_ms']}ms")
        for error in errors:
            print("BASELINE", error)
    return 0 if not errors else 1


if __name__ == "__main__":
    raise SystemExit(main())
