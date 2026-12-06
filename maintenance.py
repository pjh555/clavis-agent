#!/usr/bin/env python3
"""Conservative state maintenance CLI.

Default is dry-run.  ``--apply`` is required before any file is deleted, and
SQLite/database files are never selected by the generic file retention.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from aif.state import FileRetention  # noqa: E402
from aif.memory_hub import MemoryHub  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", default=str(Path.home() / ".local/state/clavis-agent"))
    parser.add_argument("--keep-days", type=int, default=30)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--memory", action="store_true",
                        help="also preview/apply memory consolidation")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    retention = FileRetention(args.root, keep_days=args.keep_days)
    candidates = retention.plan()
    report = {
        "root": args.root,
        "keep_days": args.keep_days,
        "apply": bool(args.apply),
        "candidates": [item.as_dict() for item in candidates],
        "bytes": sum(item.bytes for item in candidates),
    }
    if args.apply:
        report["result"] = retention.apply(candidates)
    if args.memory:
        hub = MemoryHub(Path(args.root) / "aif.sqlite3")
        report["memory"] = hub.consolidate(dry_run=not args.apply)
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(f"root={args.root} keep_days={args.keep_days} "
              f"candidates={len(candidates)} bytes={report['bytes']} "
              f"apply={bool(args.apply)}")
        for item in candidates[:20]:
            print(f"  {item.path}")
        if args.apply:
            print("result", report["result"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
