#!/usr/bin/env bash
# Isolated speech, desktop, AIF and authenticated loopback tests. No microphone needed.
set -euo pipefail
cd "$(dirname "$0")/.."
python3 -m unittest discover -s tests -p 'test_realtime*.py'
python3 scripts/benchmark-realtime.py --rounds "${CLAVIS_BENCH_ROUNDS:-100}"
