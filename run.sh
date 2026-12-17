#!/usr/bin/env bash
# One command: install, check every invoice in data/invoices, and open the results page.
#
#   ./run.sh                      everything in data/invoices
#   ./run.sh path/to/folder       another folder (or a single file)
#   NO_OPEN=1 ./run.sh            do not open a browser (CI, servers)
#
# Installs into .venv the first time (needs the internet once, for pip). After that, nothing here
# touches the network: invoices are read and decided by rules on this machine, with no API key.
set -euo pipefail
cd "$(dirname "$0")"
INVOICES="${1:-data/invoices}"

PY="${PYTHON:-python3}"
if ! "$PY" -c 'import sys; sys.exit(sys.version_info < (3, 11))' 2>/dev/null; then
  echo "Needs Python 3.11 or newer (found: $("$PY" --version 2>&1 || echo none)). Set PYTHON=/path/to/python3.12 and rerun." >&2
  exit 1
fi

if [ ! -x .venv/bin/python ]; then
  echo "Setting up (first run only)…"
  "$PY" -m venv .venv
fi
stamp=.venv/.requirements.sha
want="$("$PY" -c 'import hashlib; print(hashlib.sha256(open("requirements.txt", "rb").read()).hexdigest())')"
if [ "$(cat "$stamp" 2>/dev/null)" != "$want" ]; then
  .venv/bin/python -m pip install --quiet --disable-pip-version-check -r requirements.txt
  echo "$want" > "$stamp"
fi

.venv/bin/python seed_inventory.py > /dev/null
mkdir -p var
COLUMNS="${COLUMNS:-140}" .venv/bin/python main.py --invoice_path="$INVOICES" --summary-only | tee var/run.log
.venv/bin/python dashboard.py --batch var/last_batch.json --export var/dashboard.html > /dev/null
page="$(pwd)/var/dashboard.html"
echo
echo "Results page: $page"

if [ -z "${NO_OPEN:-}" ]; then
  if command -v open > /dev/null 2>&1; then open "$page"
  elif command -v xdg-open > /dev/null 2>&1; then xdg-open "$page" > /dev/null 2>&1 &
  elif command -v wslview > /dev/null 2>&1; then wslview "$page"
  else echo "Open that file in any web browser."
  fi
fi
