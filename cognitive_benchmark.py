#!/usr/bin/env python3
"""Run the deterministic cognitive benchmark."""
from __future__ import annotations

import argparse
import json
import tempfile
from pathlib import Path

from aif.cognitive.evaluation import load_cases, run_suite, summarize


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--file", default="evals/cognitive_scenarios.json")
    parser.add_argument("--record", default="")
    args = parser.parse_args()
    cases = load_cases(Path(args.file))
    with tempfile.TemporaryDirectory() as temp:
        results = run_suite(cases, path=Path(temp) / "aif.sqlite3")
    report = {"metrics": summarize(results),
              "results": [item.as_dict() for item in results]}
    print(json.dumps(report, ensure_ascii=False, indent=2))
    if args.record:
        Path(args.record).write_text(
            json.dumps(report, ensure_ascii=False, indent=2),
            encoding="utf-8")
    return 0 if report["metrics"]["accuracy"] >= 0.8 else 1


if __name__ == "__main__":
    raise SystemExit(main())
