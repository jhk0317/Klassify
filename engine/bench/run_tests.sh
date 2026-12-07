#!/usr/bin/env bash
# Run the bench test suite on the dashboard venv, then (when present) on Python 3.9, the EC2 version,
# where the 801-case parity sweeps are skipped (BENCH_QUICK=1): they exercise the same code paths.
set -euo pipefail
cd "$(dirname "$0")/.."
export PYTHONDONTWRITEBYTECODE=1
PY39="${PY39:-/Library/Frameworks/Python.framework/Versions/3.9/bin/python3.9}"
./.venv/bin/python -m unittest discover -s bench/tests -t . "$@"
if [ -x "$PY39" ]; then
  BENCH_QUICK=1 "$PY39" -m unittest discover -s bench/tests -t . "$@"
fi
