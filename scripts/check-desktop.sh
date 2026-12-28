#!/usr/bin/env bash
# Test real Qt Quick items with a software renderer and isolated system adapters.
set -euo pipefail
cd "$(dirname "$0")/.."
export QT_QPA_PLATFORM=offscreen QT_QUICK_BACKEND=software CLAVIS_TEST_QT=1
bash -n examples/qtquick/run.sh
python3 -m unittest discover -s tests -p 'test_desktop*.py'
"${QMLTESTRUNNER:-qmltestrunner}" -input tests/qtquick
