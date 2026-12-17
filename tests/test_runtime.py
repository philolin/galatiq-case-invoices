"""Runtime faults: the pipeline still gives every file a final decision and never pays twice.

Reference data that is missing, empty or locked; bank calls that fail or time out; a process killed
mid-payment; LLM replies that time out, break the schema or invent values."""
import shutil
import sqlite3
import threading

import pytest

from conftest import INVOICES
from invoice_agents.domain import FlagCode, Outcome
from invoice_agents.orchestrator import Pipeline
from invoice_agents.store import Ledger, Reference


def codes(result) -> set:
    return {f.code for f in result.flags}


def transfers(ledger) -> int:
    return ledger.conn.execute("SELECT COUNT(*) FROM bank_transfers").fetchone()[0]


def hold_exclusive_lock(path):
    conn = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
    conn.execute("BEGIN EXCLUSIVE")
    return conn


# --- inventory.db -------------------------------------------------------------------------------

def test_missing_inventory_is_seeded_by_the_reference_itself(tmp_path, ledger):
    path = tmp_path / "inventory.db"
    r = Pipeline(Reference(path), ledger).run(INVOICES / "invoice_1004.json")
    assert path.exists() and r.outcome is Outcome.PAID


@pytest.mark.parametrize("setup", [
    "",  # a database with no tables at all
    "CREATE TABLE inventory (item TEXT, stock INTEGER, unit_price TEXT, category TEXT);"
    "CREATE TABLE vendors (vendor_id TEXT, name TEXT, currency TEXT);",  # tables but no rows
], ids=["no tables", "empty tables"])
def test_unseeded_inventory_is_reseeded_with_a_log_line(tmp_path, ledger, capsys, setup):
    path = tmp_path / "inventory.db"
    with sqlite3.connect(path) as conn:
        conn.executescript(setup or "PRAGMA user_version = 1;")
    ref = Reference(path)
    assert ref.unavailable is None and ref.item("WidgetA").stock == 15
    assert "rebuilding it from seed_inventory.py" in capsys.readouterr().err
    assert Pipeline(ref, ledger).run(INVOICES / "invoice_1004.json").outcome is Outcome.PAID


def test_a_file_that_is_not_a_database_is_rebuilt(tmp_path):
    path = tmp_path / "inventory.db"
    path.write_bytes(b"this is not sqlite" * 100)
    assert Reference(path).item("GadgetX").stock == 5


def test_lock_that_clears_within_the_wait_lets_the_run_proceed(inventory, ledger):
    locker = hold_exclusive_lock(inventory)
    threading.Timer(0.5, lambda: locker.execute("COMMIT")).start()
    ref = Reference(inventory, wait=5)
    assert ref.unavailable is None
    assert Pipeline(ref, ledger).run(INVOICES / "invoice_1004.json").outcome is Outcome.PAID


def test_lock_that_never_clears_holds_every_file_and_the_next_run_decides_them(inventory, ledger):
    locker = hold_exclusive_lock(inventory)
    ref = Reference(inventory, wait=0.3)
    assert ref.unavailable
    held = Pipeline(ref, ledger).run_batch([INVOICES / "invoice_1004.json", INVOICES / "invoice_1002.txt"])
    assert [r.outcome for r in held] == [Outcome.HELD, Outcome.HELD]
    assert all(codes(r) == {FlagCode.INVENTORY_UNAVAILABLE} for r in held)
    assert transfers(ledger) == 0
    locker.execute("ROLLBACK")

    again = Pipeline(Reference(inventory), ledger).run_batch([INVOICES / "invoice_1004.json", INVOICES / "invoice_1002.txt"])
    assert not any(r.decided_earlier for r in again)
    assert again[0].outcome is Outcome.PAID and FlagCode.DUPLICATE_INVOICE not in codes(again[0])
    assert transfers(ledger) == 1
    assert not {i["trace_id"] for i in ledger.review_queue()} & {r.trace_id for r in held}  # the retryable holds left the queue


# --- retryable holds ----------------------------------------------------------------------------

def test_a_final_decision_is_still_returned_on_rerun(pipeline, ledger):
    first = pipeline.run(INVOICES / "invoice_1004.json")
    assert pipeline.run(INVOICES / "invoice_1004.json").decided_earlier
    assert len(ledger.runs()) == 1 and first.outcome is Outcome.PAID


def test_ledger_from_before_the_retryable_column_is_migrated(tmp_path):
    path = tmp_path / "old.db"
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE runs (trace_id TEXT PRIMARY KEY, file TEXT NOT NULL, sha256 TEXT, started_at TEXT NOT NULL, finished_at TEXT, "
                     "invoice_number TEXT, vendor_key TEXT, vendor_name TEXT, invoice_date TEXT, total TEXT, currency TEXT, tier TEXT, "
                     "outcome TEXT, reason TEXT, confidence REAL, result_json TEXT)")
        conn.execute("INSERT INTO runs (trace_id, file, sha256, started_at, outcome, result_json) VALUES ('t1', 'a.json', 'abc', 'x', 'held', '{}')")
    ledger = Ledger(path)
    assert ledger.decided("a.json", "abc")["trace_id"] == "t1"


# --- the bank fails or times out ------------------------------------------------------------------

@pytest.fixture(autouse=True)
def fast_bank(monkeypatch):
    from invoice_agents import payment
    monkeypatch.setenv("ACME_BANK_RETRY_DELAY", "0")
    monkeypatch.delenv("ACME_BANK_FAULTS", raising=False)
    monkeypatch.setattr(payment, "_plan", None)  # each test starts its fault plan from call 1


def payment_rows(ledger) -> list[tuple]:
    return [(r["status"], r["confirmation"]) for r in ledger.payments()]


def bank_rows(ledger) -> list[str]:
    return [r[0] for r in ledger.conn.execute("SELECT transfer_id FROM bank_transfers")]


@pytest.mark.parametrize("faults", ["fail_first=2", "timeout_first=2", "fail_first=1,timeout_first=1"])
def test_bank_faults_within_the_retry_budget_pay_exactly_once(pipeline, ledger, monkeypatch, faults):
    monkeypatch.setenv("ACME_BANK_FAULTS", faults)
    r = pipeline.run(INVOICES / "invoice_1004.json")
    assert r.outcome is Outcome.PAID
    assert bank_rows(ledger) == [r.payment["transfer_id"]]
    assert payment_rows(ledger) == [("sent", r.payment["transfer_id"])]


@pytest.mark.parametrize("faults, executed", [("fail_first=9", 0), ("timeout_first=9", 1)], ids=["declined", "timed out after executing"])
def test_unconfirmed_payment_is_held_for_treasury_and_the_next_run_pays_it_once(pipeline, ledger, monkeypatch, faults, executed):
    monkeypatch.setenv("ACME_BANK_FAULTS", faults)
    held = pipeline.run(INVOICES / "invoice_1004.json")
    assert held.outcome is Outcome.HELD and FlagCode.PAYMENT_NOT_CONFIRMED in codes(held) and held.payment is None
    assert [s.who for s in held.next_steps] == ["Treasury"]
    assert "can never be paid twice" in held.reason
    assert payment_rows(ledger) == [("pending", None)] and len(bank_rows(ledger)) == executed

    monkeypatch.delenv("ACME_BANK_FAULTS")
    paid = pipeline.run(INVOICES / "invoice_1004.json")
    assert not paid.decided_earlier and paid.outcome is Outcome.PAID, paid.reason
    assert bank_rows(ledger) == [paid.payment["transfer_id"]]
    assert payment_rows(ledger) == [("sent", paid.payment["transfer_id"])]
    assert pipeline.run(INVOICES / "invoice_1004.json").decided_earlier  # now final
    assert not ledger.review_queue()


def run_until_final(pipeline, paths, runs=5):
    """Rerun the folder until no file is retryable; returns the final results and how many runs it took."""
    for n in range(1, runs + 1):
        results = pipeline.run_batch(paths)
        if not any(codes(r) & {FlagCode.PAYMENT_NOT_CONFIRMED, FlagCode.INVENTORY_UNAVAILABLE} for r in results):
            return results, n
    raise AssertionError(f"still retryable after {runs} runs")


def test_random_bank_faults_over_the_whole_folder_end_where_a_clean_run_does(inventory, tmp_path, monkeypatch):
    from invoice_agents.orchestrator import collect
    paths = collect(INVOICES)
    clean = Pipeline(Reference(inventory), Ledger(tmp_path / "clean.db")).run_batch(paths)
    monkeypatch.setenv("ACME_BANK_FAULTS", "fail=0.3,timeout=0.2,seed=7")
    monkeypatch.setenv("ACME_BANK_ATTEMPTS", "2")
    ledger = Ledger(tmp_path / "faulty.db")
    final, runs = run_until_final(Pipeline(Reference(inventory), ledger), paths)
    assert runs > 1  # the plan did leave payments unconfirmed
    assert [(r.file, r.outcome) for r in final] == [(r.file, r.outcome) for r in clean]
    paid = [r for r in final if r.outcome is Outcome.PAID]
    assert sorted(bank_rows(ledger)) == sorted(r.payment["transfer_id"] for r in paid)
    assert payment_rows(ledger) and all(s == "sent" for s, _ in payment_rows(ledger))


# --- the process is killed mid-payment ------------------------------------------------------------

def run_main(folder, state, inventory, **env):
    import json
    import os
    import subprocess
    import sys
    from conftest import ROOT
    proc = subprocess.run([sys.executable, str(ROOT / "main.py"), f"--invoice_path={folder}", f"--state={state}", f"--inventory={inventory}", "--json"],
                          capture_output=True, text=True, timeout=120, env={**os.environ, "ACME_BANK_RETRY_DELAY": "0", **env})
    results = [json.loads(line) for line in proc.stdout.splitlines() if line.startswith("{")]
    return proc.returncode, results


@pytest.mark.parametrize("point", ["before_bank", "after_bank"])
def test_killed_mid_payment_then_rerun_pays_the_crashed_file_once(tmp_path, inventory, point):
    folder = tmp_path / "in"
    shutil.copytree(INVOICES, folder)
    state = tmp_path / "state.db"
    code, crashed = run_main(folder, state, inventory, ACME_CRASH_AT=f"{point}:2")
    assert code == 137
    ledger = Ledger(state)
    unfinished = [r["file"] for r in ledger.runs() if r["outcome"] is None]
    assert len(unfinished) == 1 and unfinished[0] not in {r["file"] for r in crashed}
    assert [p["status"] for p in ledger.payments()] == ["sent", "pending"]
    assert transfers(ledger) == (1 if point == "before_bank" else 2)

    code, rerun = run_main(folder, state, inventory)
    assert code == 0 and {r["outcome"] for r in rerun} <= {"paid", "held", "rejected"}
    by_file = {r["file"]: r for r in rerun}
    assert set(by_file) == {p.name for p in folder.iterdir()}
    assert by_file[unfinished[0]]["outcome"] == "paid" and not by_file[unfinished[0]]["decided_earlier"]
    paid_keys = {r["payment"]["idempotency_key"] for r in rerun if r["outcome"] == "paid"}
    assert transfers(ledger) == len(paid_keys) == sum(p["status"] == "sent" for p in ledger.payments()) == len(ledger.payments())

    code, third = run_main(folder, state, inventory)  # the same folder again after the crash: nothing is redone
    assert code == 0 and all(r["decided_earlier"] for r in third)
    assert transfers(ledger) == len(paid_keys)
