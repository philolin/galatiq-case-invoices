#!/usr/bin/env bash
# One command: install, check every invoice in data/invoices, and open the results page, where a person
# approves and pays, or rejects, each held invoice. Ctrl-C closes the page.
#
#   ./run.sh                      everything in data/invoices
#   ./run.sh path/to/folder       another folder (or a single file)
#   NO_OPEN=1 ./run.sh            write var/dashboard.html and exit, with no browser and no page to answer on (CI)
#   PORT=9000 ./run.sh            serve the page on another port (default 8765)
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
echo
if [ -n "${NO_OPEN:-}" ]; then
  echo "Results page: $(pwd)/var/dashboard.html"
  exit 0
fi
# The page only this computer can reach, with Approve and Reject on each held invoice. Ctrl-C closes it.
exec .venv/bin/python dashboard.py --serve --port "${PORT:-8765}"
