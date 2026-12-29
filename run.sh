#!/usr/bin/env bash
# Run the Google Maps scraper. Any arguments are passed through, e.g.
#   ./run.sh -q "roofers in Dallas TX" -n 40
# Console output is also saved to logs/run_YYYYmmdd_HHMMSS.log
set -euo pipefail
cd "$(dirname "$0")"

if [ ! -x .venv/bin/python ]; then
  echo "Not set up yet. Run ./setup.sh first." >&2
  exit 1
fi
mkdir -p logs output
LOG="logs/run_$(date +%Y%m%d_%H%M%S).log"
echo "Run log: $LOG"

set +e
.venv/bin/python gmaps_scraper.py "$@" 2>&1 | tee "$LOG"
RC=${PIPESTATUS[0]}
set -e
exit "$RC"
