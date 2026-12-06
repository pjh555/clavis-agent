#!/usr/bin/env bash
# Local quality gate for the standalone agent repository.
set -euo pipefail
cd "$(dirname "$0")/.."
python3 -m compileall -q aif config_store.py clavis-agentd.py
python3 -m unittest discover -s tests
git diff --check
