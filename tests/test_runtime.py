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
