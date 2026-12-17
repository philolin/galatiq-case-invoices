"""SQLite access. inventory.db is read-only reference data; the state DB is the AP ledger.

The ledger holds every run, the append-only audit trail, the review queue, and payments.
Payments are keyed by an idempotency key with a PRIMARY KEY constraint, so the database itself
refuses a second payment for the same vendor invoice.
"""
from __future__ import annotations

import contextlib
import difflib
import json
import sqlite3
import sys
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from . import normalize as norm
from .normalize import vendor_key


# Same vendor, goods and total within this many days is treated as a resubmission; further apart it is
# more likely a recurring order. See docs/decision-log.md.
RESUBMISSION_WINDOW_DAYS = 21


def now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds")


@dataclass(frozen=True)
class CatalogItem:
    sku: str
    stock: int
    unit_price: Decimal | None
    code: str | None = None


@dataclass(frozen=True)
class VendorMatch:
    vendor_id: str | None
    name: str | None
    kind: str  # exact | lookalike | fuzzy | none
    score: float
    currency: str | None = None
    closest: str | None = None  # best candidate when there is no match, for the reviewer


class Reference:
    """Read-only snapshot of inventory.db, loaded once at startup so nothing later can hit a lock.

    A missing or unseeded inventory.db is reseeded from seed_inventory.py. A locked one is waited for,
    up to `wait` seconds. If it still cannot be read, `unavailable` says why and holds every invoice."""

    def __init__(self, path: Path, wait: float = 5.0):
        self.unavailable: str | None = None
        self._items: dict[str, CatalogItem] = {}
        self._vendors: list[tuple[str, str, str]] = []
        try:
            snapshot = _read_reference(path, wait)
            if snapshot is None:
                _reseed(path)
                snapshot = _read_reference(path, wait)
            if snapshot is None:
                raise sqlite3.DatabaseError("still empty after reseeding")
        except sqlite3.Error as e:
            self.unavailable = f"{path.name} could not be read ({e})"
            return
        items, self._vendors = snapshot
        catalog = [CatalogItem(r[0], r[1], Decimal(r[2]) if r[2] else None, r[3]) for r in items]
        self._items = {}
        for item in catalog:
            for name in (item.sku, item.code):
                if name:
                    self._items[norm.item_keys(name)[0]] = item

    def item(self, name: str) -> CatalogItem | None:
        """The catalog item a printed name or part code refers to, ignoring case, spacing, punctuation and a plural 's'."""
        return next((self._items[k] for k in norm.item_keys(name) if k in self._items), None)

    def items(self) -> list[CatalogItem]:
        return sorted(set(self._items.values()), key=lambda i: i.sku)

    def match_vendor(self, name: str | None) -> VendorMatch:
        key = vendor_key(name)
        if not key:
            return VendorMatch(None, None, "none", 0.0)
        best: VendorMatch = VendorMatch(None, None, "none", 0.0)
        skeleton = vendor_key(norm.latin_skeleton(name))
        for vendor_id, vname, currency in self._vendors:
            score = difflib.SequenceMatcher(None, key, vendor_key(vname)).ratio()
            if score == 1.0:
                return VendorMatch(vendor_id, vname, "exact", 1.0, currency)
            if skeleton == vendor_key(vname):  # spelled with Cyrillic or Greek letters that look Latin
                return VendorMatch(vendor_id, vname, "lookalike", score, currency)
            if score > best.score:
                best = VendorMatch(vendor_id, vname, "fuzzy", score, currency)
        return best if best.score >= 0.85 else VendorMatch(None, None, "none", best.score, closest=best.name)


def _read_reference(path: Path, wait: float) -> tuple[list, list] | None:
    """Inventory and vendor rows, or None when the file is missing, not a database, or has no inventory.
    A lock held by another writer is retried with backoff until `wait` runs out, then raised."""
    deadline, delay = time.monotonic() + wait, 0.05
    while True:
        if not path.exists():
            return None
        try:
            conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=min(delay, wait))
            try:
                tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
                if not {"inventory", "vendors"} <= tables:
                    return None
                if "code" not in {r[1] for r in conn.execute("PRAGMA table_info(inventory)")}:
                    return None  # built by an older seed script: rebuild it
                items = conn.execute("SELECT item, stock, unit_price, code FROM inventory").fetchall()
                vendors = conn.execute("SELECT vendor_id, name, currency FROM vendors").fetchall()
            finally:
                conn.close()
            return (items, vendors) if items and vendors else None
        except sqlite3.OperationalError:  # locked or busy: another writer holds it
            if time.monotonic() + delay > deadline:
                raise
            time.sleep(delay)
            delay = min(delay * 2, 1.0)
        except sqlite3.DatabaseError:  # not a database at all: rebuild it like an empty one
            return None


def _reseed(path: Path) -> None:
    from seed_inventory import seed

    print(f"{path} is missing or has no inventory data; rebuilding it from seed_inventory.py", file=sys.stderr)
    with contextlib.redirect_stdout(sys.stderr):  # keep stdout clean for --json
        seed(path)


_SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    trace_id TEXT PRIMARY KEY, file TEXT NOT NULL, sha256 TEXT, started_at TEXT NOT NULL, finished_at TEXT,
    invoice_number TEXT, vendor_key TEXT, vendor_name TEXT, invoice_date TEXT, total TEXT, currency TEXT,
    tier TEXT, outcome TEXT, reason TEXT, confidence REAL, result_json TEXT, lines_sig TEXT,
    retryable INTEGER NOT NULL DEFAULT 0);  -- 1: held for an infrastructure fault, not a final decision
CREATE TABLE IF NOT EXISTS audit_events (
    trace_id TEXT NOT NULL, seq INTEGER NOT NULL, ts TEXT NOT NULL, stage TEXT NOT NULL, actor TEXT NOT NULL,
    verdict TEXT NOT NULL, evidence_json TEXT NOT NULL, PRIMARY KEY (trace_id, seq));
CREATE TABLE IF NOT EXISTS review_queue (
    trace_id TEXT PRIMARY KEY, file TEXT, invoice_number TEXT, vendor_name TEXT, total TEXT, currency TEXT,
    confidence REAL, reasons_json TEXT, flagged_fields_json TEXT, status TEXT NOT NULL DEFAULT 'open', created_at TEXT);
CREATE TABLE IF NOT EXISTS payments (
    idempotency_key TEXT PRIMARY KEY, trace_id TEXT NOT NULL, vendor_id TEXT NOT NULL, invoice_number TEXT NOT NULL,
    amount TEXT NOT NULL, currency TEXT NOT NULL, status TEXT NOT NULL, created_at TEXT NOT NULL, confirmation TEXT);
CREATE TABLE IF NOT EXISTS bank_transfers (
    idempotency_key TEXT PRIMARY KEY, payee TEXT NOT NULL, amount TEXT NOT NULL, currency TEXT NOT NULL,
    transfer_id TEXT NOT NULL, executed_at TEXT NOT NULL);
CREATE TRIGGER IF NOT EXISTS audit_no_update BEFORE UPDATE ON audit_events BEGIN SELECT RAISE(ABORT, 'audit_events is append-only'); END;
CREATE TRIGGER IF NOT EXISTS audit_no_delete BEFORE DELETE ON audit_events BEGIN SELECT RAISE(ABORT, 'audit_events is append-only'); END;
"""


# Which earlier runs a check may compare against. A run counts once it is final, or once it left a pending payment
# (a bank call whose answer was lost, or a crash): that money may have moved. And when this file itself left a pending
# payment, it was approved before any run that started after the reservation, so those runs do not count: the retry
# then reaches the same decision as the first attempt and resumes the same payment, as a fault-free run would.
# Both ? are the current trace id.
_COMMITTED = """(NOT r.retryable OR (p.status = 'pending' AND r.file != (SELECT file FROM runs WHERE trace_id = ?)))
    AND r.started_at < COALESCE((SELECT MIN(p2.created_at) FROM payments p2 JOIN runs r2 ON r2.trace_id = p2.trace_id
        WHERE p2.status = 'pending' AND r2.file = (SELECT file FROM runs WHERE trace_id = ?)), '9999')"""


class Ledger:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self.conn = sqlite3.connect(path, isolation_level=None)  # explicit transactions only
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.executescript(_SCHEMA)
        columns = {r[1] for r in self.conn.execute("PRAGMA table_info(runs)")}
        if "lines_sig" not in columns:  # ledgers created before this column existed
            self.conn.execute("ALTER TABLE runs ADD COLUMN lines_sig TEXT")
        if "retryable" not in columns:
            self.conn.execute("ALTER TABLE runs ADD COLUMN retryable INTEGER NOT NULL DEFAULT 0")

    # runs ----------------------------------------------------------------------------------
    def start_run(self, trace_id: str, file: str, sha256: str | None) -> None:
        self.conn.execute("INSERT INTO runs (trace_id, file, sha256, started_at) VALUES (?, ?, ?, ?)",
                          (trace_id, file, sha256, now()))

    def finish_run(self, trace_id: str, **cols: Any) -> None:
        cols["finished_at"] = now()
        assignments = ", ".join(f"{k} = ?" for k in cols)
        self.conn.execute(f"UPDATE runs SET {assignments} WHERE trace_id = ?", (*cols.values(), trace_id))

    def prior_runs(self, trace_id: str, vkey: str, invoice_number: str | None, invoice_date: str | None,
                   total: str | None, sha256: str | None, lines_sig: str | None = None, currency: str | None = None) -> list[sqlite3.Row]:
        """Earlier runs that look like the same obligation: same file bytes, same vendor+number,
        same vendor+date+total, or same vendor+line items+total within RESUBMISSION_WINDOW_DAYS.
        An earlier run whose vendor could not be read matches on line items and total alone, so a copy of a
        half-read invoice is not paid while the original waits in the review queue.
        A retryable run decided nothing, so it is not an earlier copy of anything, unless it left a payment the bank
        may have executed: that money counts as paid until the file's own retry settles it."""
        return self.conn.execute(
            f"""SELECT r.*, p.status AS payment_status FROM runs r
               LEFT JOIN payments p ON p.trace_id = r.trace_id
               WHERE r.trace_id != ? AND r.outcome IS NOT NULL AND {_COMMITTED} AND (
                    (r.sha256 = ?)
                 OR (r.vendor_key = ? AND ? != '' AND r.invoice_number = ?)
                 OR (r.vendor_key = ? AND ? != '' AND r.invoice_date = ? AND r.total = ? AND r.currency IS ?)
                 OR (r.vendor_key = ? AND ? != '' AND r.lines_sig = ? AND r.total = ? AND r.currency IS ?
                     AND abs(julianday(r.invoice_date) - julianday(?)) <= ?)
                 OR (r.vendor_key = '' AND r.lines_sig = ? AND r.total = ? AND r.currency IS ?))
               ORDER BY r.started_at""",
            (trace_id, trace_id, trace_id, sha256, vkey, vkey, invoice_number, vkey, vkey, invoice_date, total, currency, vkey, vkey, lines_sig, total,
             currency, invoice_date, RESUBMISSION_WINDOW_DAYS, lines_sig, total, currency)).fetchall()

    def vendor_runs_near(self, trace_id: str, vkey: str, invoice_date: str, days: int) -> list[sqlite3.Row]:
        """Final decisions for the same vendor whose invoice date is within `days` of this one."""
        return self.conn.execute(
            f"""SELECT r.* FROM runs r LEFT JOIN payments p ON p.trace_id = r.trace_id
               WHERE r.trace_id != ? AND r.vendor_key = ? AND ? != '' AND r.outcome IS NOT NULL
               AND abs(julianday(r.invoice_date) - julianday(?)) <= ? AND {_COMMITTED} ORDER BY r.started_at""",
            (trace_id, vkey, vkey, invoice_date, days, trace_id, trace_id)).fetchall()

    def decided(self, file: str, sha256: str) -> sqlite3.Row | None:
        """The final decision for these bytes under this name. A retryable hold is not one: the file is decided again."""
        return self.conn.execute("SELECT * FROM runs WHERE file = ? AND sha256 = ? AND result_json IS NOT NULL AND NOT retryable "
                                 "ORDER BY started_at LIMIT 1", (file, sha256)).fetchone()

    def runs(self) -> list[sqlite3.Row]:
        return self.conn.execute("SELECT * FROM runs ORDER BY started_at").fetchall()

    def run(self, trace_id: str) -> sqlite3.Row | None:
        return self.conn.execute("SELECT * FROM runs WHERE trace_id = ? OR trace_id LIKE ?", (trace_id, f"{trace_id}%")).fetchone()

    # audit ---------------------------------------------------------------------------------
    def audit(self, trace_id: str, stage: str, actor: str, verdict: str, evidence: dict[str, Any]) -> None:
        seq = self.conn.execute("SELECT COALESCE(MAX(seq), 0) + 1 FROM audit_events WHERE trace_id = ?", (trace_id,)).fetchone()[0]
        self.conn.execute("INSERT INTO audit_events VALUES (?, ?, ?, ?, ?, ?, ?)",
                          (trace_id, seq, now(), stage, actor, verdict, json.dumps(evidence, default=str, sort_keys=True)))

    def audit_trail(self, trace_id: str) -> list[sqlite3.Row]:
        return self.conn.execute("SELECT * FROM audit_events WHERE trace_id = ? ORDER BY seq", (trace_id,)).fetchall()

    # review queue --------------------------------------------------------------------------
    def enqueue_review(self, trace_id: str, **cols: Any) -> None:
        cols = {"trace_id": trace_id, "created_at": now(), **cols}
        self.conn.execute(f"INSERT OR REPLACE INTO review_queue ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
                          tuple(cols.values()))

    def close_retried(self, trace_id: str, file: str) -> None:
        """This run decided the file again, so the earlier retryable holds for it need no person."""
        self.conn.execute("UPDATE review_queue SET status = 'retried' WHERE status = 'open' AND trace_id IN "
                          "(SELECT trace_id FROM runs WHERE file = ? AND retryable AND trace_id != ?)", (file, trace_id))

    def review_queue(self) -> list[sqlite3.Row]:
        return self.conn.execute("SELECT * FROM review_queue WHERE status = 'open' ORDER BY created_at").fetchall()

    # payments ------------------------------------------------------------------------------
    def payment(self, idempotency_key: str) -> sqlite3.Row | None:
        return self.conn.execute("SELECT * FROM payments WHERE idempotency_key = ?", (idempotency_key,)).fetchone()

    def payments(self) -> list[sqlite3.Row]:
        return self.conn.execute("SELECT * FROM payments ORDER BY created_at").fetchall()
