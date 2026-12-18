#!/usr/bin/env bash
# Rerun every command whose result the README or PR quotes, and save each one's real output in docs/evidence/.
# Each file starts with the command, the commit it ran on, the time, and the exit code, so a reader can rerun it.
#
#   scripts/evidence.sh            all of them (about 4 minutes; needs Chromium for the e2e step)
#   scripts/evidence.sh dev-score  one of them
#
# Everything except the one pip download runs through scripts/offline.sh, inside a network namespace with no route out.
set -uo pipefail
cd "$(dirname "$0")/.."
OUT=docs/evidence
mkdir -p "$OUT"
WHEELS="${WHEELS:-/tmp/evidence-wheelhouse}"
COMMIT="$(git rev-parse --short HEAD)"
[ -z "$(git status --porcelain -- invoice_agents main.py dashboard.py run.sh e2e eval tests .claude)" ] || { echo "commit first: evidence must match a commit" >&2; exit 1; }

record() {  # record <name> <command...>
  local name="$1"; shift
  local file="$OUT/$name.txt"
  { echo "\$ $*"; echo "# commit $COMMIT · $(date -u +%Y-%m-%dT%H:%M:%SZ) · run by scripts/evidence.sh"; echo; } > "$file"
  ( "$@" ) >> "$file" 2>&1
  local code=$?
  printf '\n# exit code %s\n' "$code" >> "$file"
  echo "$name: exit $code -> $file"
}

offline() { scripts/offline.sh "$@"; }

fresh_clone_offline_run() {
  local dir; dir="$(mktemp -d)"
  git clone --quiet . "$dir/clone"
  cd "$dir/clone"
  echo "fresh clone of $COMMIT in $dir/clone; pip may use only the local wheel folder; no network route"
  offline python -c "import socket
try: socket.create_connection(('pypi.org', 443), timeout=5); print('NETWORK REACHABLE')
except OSError as e: print('network check: no route out (' + type(e).__name__ + ')')"
  offline env PIP_NO_INDEX=1 PIP_FIND_LINKS="$WHEELS" NO_OPEN=1 ./run.sh
}

second_run() {  # second_run [commit]: on a fresh clone at that commit (default HEAD)
  local dir; dir="$(mktemp -d)"
  git clone --quiet . "$dir/clone" && cd "$dir/clone" && git checkout --quiet "${1:-HEAD}" && echo "commit $(git rev-parse --short HEAD)"
  transfers() { python -c "import sqlite3; c = sqlite3.connect('var/ap_state.db'); print(c.execute('select count(*) from runs').fetchone()[0], 'decisions;', c.execute('select count(*) from bank_transfers').fetchone()[0], 'bank transfers:', ' '.join(r[0] for r in c.execute('select transfer_id from bank_transfers order by transfer_id')))"; }
  echo "== first ./run.sh"; offline env PIP_NO_INDEX=1 PIP_FIND_LINKS="$WHEELS" NO_OPEN=1 ./run.sh | tail -4; transfers
  echo "== second ./run.sh on the same folder"; offline env NO_OPEN=1 ./run.sh | tail -4; transfers
}

ledger_after_two_runs() {  # the payment ledger itself, after ./run.sh twice on a fresh clone
  local dir; dir="$(mktemp -d)"
  git clone --quiet . "$dir/clone" && cd "$dir/clone"
  offline env PIP_NO_INDEX=1 PIP_FIND_LINKS="$WHEELS" NO_OPEN=1 ./run.sh > /dev/null
  offline env NO_OPEN=1 ./run.sh > /dev/null
  python - <<'PY'
import sqlite3
c = sqlite3.connect("var/ap_state.db")
print("runs of ./run.sh: 2")
print("decisions recorded:", c.execute("select count(*) from runs where outcome is not null").fetchone()[0])
for table in ("payments", "bank_transfers"):
    cols = [r[1] for r in c.execute(f"pragma table_info({table})")]
    rows = c.execute(f"select * from {table}").fetchall()
    print(f"\n{table} ({len(rows)} rows)\n" + " | ".join(cols))
    for r in rows:
        print(" | ".join(str(v) for v in r))
PY
}

replay_all() {
  offline python main.py --reset --invoice_path=data/invoices --summary-only > /dev/null
  local n=0
  for t in $(python -c "import sqlite3; print(' '.join(r[0] for r in sqlite3.connect('var/ap_state.db').execute('select trace_id from runs order by started_at')))"); do
    offline python main.py --replay "$t" | grep -E "Replay of trace|re-derived|MISMATCH" ; n=$((n + 1))
  done
  echo "replayed $n decisions"
}

timing() {  # wall time of one decision run over the 20 samples on a fresh ledger, 5 runs
  local i
  for i in 1 2 3 4 5; do
    offline python - <<'T'
import subprocess, sys, time
t = time.perf_counter()
subprocess.run([sys.executable, "main.py", "--reset", "--invoice_path=data/invoices", "--summary-only"], check=True, stdout=subprocess.DEVNULL)
print(f"{time.perf_counter() - t:.2f} s")
T
  done
}

ARGS=("$@")
more_commands() {  # the README's "More commands", each run once
  local t
  set -x
  offline python main.py --reset --invoice_path=data/invoices/invoice_1004.json
  t="$(python -c "import sqlite3; print(sqlite3.connect('var/ap_state.db').execute('select trace_id from runs').fetchone()[0])")"
  offline python main.py --replay "$t"
  offline python main.py --invoice_path=data/invoices --summary-only > /dev/null
  offline python main.py --queue
  offline python dashboard.py
  offline python -m eval.mutate --seed 7 --layouts std,alt,alt2 --out "$(mktemp -d)/heldout" | tail -3
}

sel() { [ ${#ARGS[@]} -eq 0 ] || [[ " ${ARGS[*]} " == *" $1 "* ]]; }

[ -d "$WHEELS" ] || pip download --quiet -r requirements.txt -d "$WHEELS"
sel dev-score     && record dev-score     offline python -m eval.score --strict --title "dev set (data/invoices)"
sel heldout-score && record heldout-score offline python -m eval.score --gold eval/heldout/gold.json --invoices eval/heldout/invoices --title "held-out (seed 31337)"
sel heldout2-score && record heldout2-score offline python -m eval.score --gold eval/heldout2/gold.json --invoices eval/heldout2/invoices --title "held-out (seed 4721, traps)"
sel chaos         && record chaos         offline python -m eval.chaos --invoices eval/heldout2/invoices --seed 11
sel ledger        && record ledger        ledger_after_two_runs
sel llm-replay    && record llm-replay    offline python -m eval.score --strict --llm replay --title "dev set, recorded Gemini responses"
sel unit-tests    && record unit-tests    offline python -m pytest -q -p no:cacheprovider
sel e2e           && record e2e           offline env CHROMIUM_PATH="${CHROMIUM_PATH:-}" PIP_NO_INDEX=1 PIP_FIND_LINKS="$WHEELS" python -m pytest e2e -q -s -p no:cacheprovider
sel offline-run   && record offline-run   fresh_clone_offline_run
sel second-run    && record second-run    second_run
sel second-run-before-fix && record second-run-before-fix second_run 9d40c95  # PR #2's head, before run.sh stopped resetting the ledger
sel verify        && record verify        env VERIFY_WHEELS="$WHEELS" CHROMIUM_PATH="${CHROMIUM_PATH:-}" python .claude/skills/verify/scorecard.py --note "scripts/evidence.sh"
sel replay-all    && record replay-all    replay_all
sel guards        && record guards        offline python -m eval.guards
sel realistic-score && record realistic-score offline python -m eval.score --gold eval/realistic/gold.json --invoices eval/realistic/invoices --title "realistic set (12, written blind), rules only"
sel realistic-llm && record realistic-llm offline python -m eval.score --llm replay --gold eval/realistic/gold.json --invoices eval/realistic/invoices --title "realistic set (12, written blind), recorded Gemini responses"
sel sealed-score  && record sealed-score  offline python -m eval.score --gold eval/sealed/gold.json --invoices eval/sealed/invoices --title "sealed set (24, written blind; no longer sealed), rules only"
sel sealed-llm    && record sealed-llm    offline python -m eval.score --llm replay --gold eval/sealed/gold.json --invoices eval/sealed/invoices --title "sealed set (24), recorded Gemini responses"
sel adversarial-score && record adversarial-score offline python -m eval.score --gold eval/adversarial/gold.json --invoices eval/adversarial/invoices --title "adversarial set (28, written by the after-grader), rules only"
sel adversarial-llm && record adversarial-llm offline python -m eval.score --llm replay --gold eval/adversarial/gold.json --invoices eval/adversarial/invoices --title "adversarial set (28), recorded Gemini responses"
sel attack2-score && record attack2-score offline python -m eval.score --gold eval/attack2/gold.json --invoices eval/attack2/invoices --title "second attack set (24, written by the second grader), rules only"
sel attack3-score && record attack3-score offline python -m eval.score --gold eval/attack3/gold.json --invoices eval/attack3/invoices --title "third attack set (23, written by the third grader), rules only"
sel advisor       && record advisor       offline python -m eval.advisor --llm replay
sel timing        && record timing        timing
sel lint          && record lint          sh -c "ruff check . && ruff format --check . && mypy invoice_agents main.py dashboard.py eval"
sel more-commands && record more-commands more_commands
exit 0
