#!/usr/bin/env bash
# The review page: pay or reject held invoices, with your name and a reason. Opens http://127.0.0.1:8765
#
#   ./review.sh                   serve on port 8765 and open a browser
#   NO_OPEN=1 ./review.sh         do not open a browser
#   PORT=9000 ./review.sh         another port
# Needs ./run.sh to have run once. Only this machine can reach the page. Ctrl-C stops it.
set -euo pipefail
cd "$(dirname "$0")"
if [ ! -x .venv/bin/python ] || [ ! -f var/ap_state.db ]; then
  echo "Run ./run.sh first: it checks the invoices this page lets you answer." >&2
  exit 1
fi
exec .venv/bin/python dashboard.py --serve --port "${PORT:-8765}"
