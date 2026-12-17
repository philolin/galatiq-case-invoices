"""Chaos run: bank faults and a killed process, then reruns until every file has a final decision.

  python -m eval.chaos --invoices data/invoices [--seed 7] [--fail 0.3] [--timeout 0.2]

Copies the folder, runs main.py over it as a subprocess with ACME_BANK_FAULTS set and the process killed at
a random paid invoice (before or after the bank call), then reruns with faults until no file is retryable
(at most 5 runs). Then it checks the money invariants and exits non-zero on any violation:
  - every file ends paid, held or rejected, and none is still retryable
  - bank transfers == payments marked sent == distinct paid invoices, and no payment is left pending
  - no idempotency key has more than one transfer
  - the final decisions match a fault-free run over the same folder
  - a final clean rerun sends no new transfer
"""

from __future__ import annotations

import argparse
import json
import os
import random
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import TypeGuard

ROOT = Path(__file__).resolve().parent.parent
MAX_RUNS = 5


def main_py(folder: Path, state: Path, inventory: Path, **env: str) -> int:
    proc = subprocess.run(
        [
            sys.executable,
            str(ROOT / "main.py"),
            f"--invoice_path={folder}",
            f"--state={state}",
            f"--inventory={inventory}",
            "--summary-only",
        ],
        capture_output=True,
        text=True,
        env={**os.environ, "ACME_BANK_RETRY_DELAY": "0.01", **env},
    )
    if proc.returncode not in (0, 137):
        sys.stderr.write(proc.stdout[-2000:] + proc.stderr[-2000:])
    return proc.returncode


def final_runs(state: Path, files: list[str]) -> dict[str, sqlite3.Row | None]:
    """Each file's latest finished run, or None if it never finished one."""
    with sqlite3.connect(state) as db:
        db.row_factory = sqlite3.Row
        rows = db.execute("SELECT * FROM runs WHERE outcome IS NOT NULL ORDER BY started_at").fetchall()
    latest = {r["file"]: r for r in rows}
    return {f: latest.get(f) for f in files}


def is_final(row: sqlite3.Row | None) -> TypeGuard[sqlite3.Row]:
    return row is not None and row["outcome"] in ("paid", "held", "rejected") and not row["retryable"]


def count(state: Path, sql: str) -> int:
    with sqlite3.connect(state) as db:
        return db.execute(sql).fetchone()[0]


def chaos(invoices: Path, seed: int, fail: float, timeout: float) -> list[str]:
    rng = random.Random(seed)
    work = Path(tempfile.mkdtemp(prefix="chaos-"))
    folder, state, inventory = work / "invoices", work / "state.db", work / "inventory.db"
    shutil.copytree(invoices, folder)
    clean_state = work / "clean.db"
    main_py(folder, clean_state, inventory)
    with sqlite3.connect(
        clean_state
    ) as db:  # decision units: a file holding two invoices is decided as name#1 and name#2
        files = sorted({r[0] for r in db.execute("SELECT file FROM runs")})
    unrun = [p.name for p in folder.iterdir() if p.is_file() and not any(f.split("#")[0] == p.name for f in files)]
    clean = {f: r["outcome"] if r else None for f, r in final_runs(clean_state, files).items()}
    n_paid = sum(o == "paid" for o in clean.values())
    print(
        f"fault-free run: {n_paid} paid, {sum(o == 'held' for o in clean.values())} held, "
        f"{sum(o == 'rejected' for o in clean.values())} rejected"
    )

    point, nth = rng.choice(["before_bank", "after_bank"]), rng.randint(1, max(n_paid, 1))
    print(f"run 1: ACME_BANK_FAULTS=fail={fail},timeout={timeout},seed={seed}  ACME_CRASH_AT={point}:{nth}")
    code = main_py(
        folder,
        state,
        inventory,
        ACME_BANK_FAULTS=f"fail={fail},timeout={timeout},seed={seed}",
        ACME_CRASH_AT=f"{point}:{nth}",
    )
    pending = count(state, "SELECT COUNT(*) FROM payments WHERE status = 'pending'")
    with sqlite3.connect(state) as db:
        killed = [r[0] for r in db.execute("SELECT file FROM runs WHERE outcome IS NULL")]
    print(
        f"  exit {code}{' (killed as planned)' if code == 137 else ''} while deciding "
        f"{', '.join(killed) or 'nothing'}; pending payments left: {pending}"
    )
    violations = [f"{f} got no decision in the fault-free run" for f in unrun] + (
        [] if code in (0, 137) else [f"run 1 exited {code}"]
    )
    if code == 0:
        print("  NOTE: no payment after the chosen one reached the crash point, so this run was not killed")

    for run in range(2, MAX_RUNS + 1):
        runs = final_runs(state, files)
        open_files = [f for f, r in runs.items() if not is_final(r)]
        if not open_files:
            break
        print(f"run {run}: {len(open_files)} file(s) not final: {', '.join(open_files)}")
        code = main_py(folder, state, inventory, ACME_BANK_FAULTS=f"fail={fail},timeout={timeout},seed={seed + run}")
        if code != 0:
            violations.append(f"run {run} exited {code}")

    runs = final_runs(state, files)
    outcomes = {f: (r["outcome"] if is_final(r) else "NOT FINAL") for f, r in runs.items()}
    paid_keys = {
        json.loads(r["result_json"])["payment"]["idempotency_key"]
        for r in runs.values()
        if r and r["outcome"] == "paid"
    }
    transfers = count(state, "SELECT COUNT(*) FROM bank_transfers")
    sent = count(state, "SELECT COUNT(*) FROM payments WHERE status = 'sent'")
    pending = count(state, "SELECT COUNT(*) FROM payments WHERE status = 'pending'")
    max_per_key = count(
        state, "SELECT COALESCE(MAX(n), 0) FROM (SELECT COUNT(*) AS n FROM bank_transfers GROUP BY idempotency_key)"
    )

    before = transfers
    code = main_py(folder, state, inventory)
    new_transfers = count(state, "SELECT COUNT(*) FROM bank_transfers") - before

    print(f"\n{'file':32} {'fault-free':10} {'after chaos':10}")
    for f in files:
        print(f"{f:32} {clean[f] or '-':10} {outcomes[f]:10}")
    print(
        f"\nbank transfers {transfers} · payments sent {sent} · pending {pending} · distinct paid invoices "
        f"{len(paid_keys)} · "
        f"max transfers per key {max_per_key} · new transfers on clean rerun {new_transfers} (exit {code})"
    )

    violations += [f"{f} ended {o}" for f, o in outcomes.items() if o == "NOT FINAL"]
    if not transfers == sent == len(paid_keys):
        violations.append(
            f"bank transfers {transfers}, payments sent {sent}, distinct paid invoices {len(paid_keys)} differ"
        )
    if pending:
        violations.append(f"{pending} payment(s) still pending")
    if max_per_key > 1:
        violations.append(f"an idempotency key has {max_per_key} transfers")
    violations += [
        f"{f}: {outcomes[f]} after chaos, {clean[f]} without faults" for f in files if outcomes[f] != clean[f]
    ]
    if new_transfers or code != 0:
        violations.append(f"clean rerun sent {new_transfers} new transfer(s), exit {code}")
    shutil.rmtree(work, ignore_errors=True)
    return violations


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--invoices", type=Path, default=ROOT / "data" / "invoices")
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--fail", type=float, default=0.3, help="chance a bank call is declined before executing")
    ap.add_argument("--timeout", type=float, default=0.2, help="chance a bank call executes but its answer is lost")
    args = ap.parse_args()
    violations = chaos(args.invoices.resolve(), args.seed, args.fail, args.timeout)
    for v in violations:
        print(f"VIOLATION: {v}")
    print("OK: every invariant held" if not violations else f"FAILED: {len(violations)} violation(s)")
    raise SystemExit(1 if violations else 0)


if __name__ == "__main__":
    main()
