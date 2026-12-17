"""SQLite access. inventory.db is read-only reference data; the state DB is the AP ledger.

The ledger holds every run, the append-only audit trail, the review queue, and payments.
Payments are keyed by an idempotency key with a PRIMARY KEY constraint, so the database itself
refuses a second payment for the same vendor invoice.
"""
from __future__ import annotations

import difflib
import json
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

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


@dataclass(frozen=True)
class VendorMatch:
    vendor_id: str | None
    name: str | None
    kind: str  # exact | alias | fuzzy | none
    score: float
    currency: str | None = None
    closest: str | None = None  # best candidate when there is no match, for the reviewer


class Reference:
    """Read-only view of inventory.db."""

    def __init__(self, path: Path):
        if not path.exists():
            raise FileNotFoundError(f"{path} not found. Run: python seed_inventory.py")
        self.conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        self.conn.row_factory = sqlite3.Row

    def item(self, sku: str) -> CatalogItem | None:
        row = self.conn.execute("SELECT item, stock, unit_price FROM inventory WHERE lower(item) = lower(?)", (sku,)).fetchone()
        if row is None:
            return None
        return CatalogItem(row["item"], row["stock"], Decimal(row["unit_price"]) if row["unit_price"] else None)

    def items(self) -> list[CatalogItem]:
        return [self.item(r[0]) for r in self.conn.execute("SELECT item FROM inventory ORDER BY item")]

    def vendor_names(self, vendor_id: str) -> list[str]:
        """The approved legal name and every registered former name or alias."""
        return [r[0] for r in self.conn.execute(
            "SELECT name FROM vendors WHERE vendor_id = ? UNION ALL SELECT alias FROM vendor_aliases WHERE vendor_id = ?", (vendor_id, vendor_id))]

    def match_vendor(self, name: str | None) -> VendorMatch:
        key = vendor_key(name)
        if not key:
            return VendorMatch(None, None, "none", 0.0)
        rows = self.conn.execute(
            "SELECT v.vendor_id, v.name, v.currency, v.name AS label, 'exact' AS kind FROM vendors v "
            "UNION ALL SELECT v.vendor_id, v.name, v.currency, a.alias, 'alias' FROM vendor_aliases a JOIN vendors v USING (vendor_id)"
        ).fetchall()
        best: VendorMatch = VendorMatch(None, None, "none", 0.0)
        for r in rows:
            score = difflib.SequenceMatcher(None, key, vendor_key(r["label"])).ratio()
            if score == 1.0:
                return VendorMatch(r["vendor_id"], r["name"], r["kind"], 1.0, r["currency"])
            if score > best.score:
                best = VendorMatch(r["vendor_id"], r["name"], "fuzzy", score, r["currency"])
        return best if best.score >= 0.85 else VendorMatch(None, None, "none", best.score, closest=best.name)


_SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    trace_id TEXT PRIMARY KEY, file TEXT NOT NULL, sha256 TEXT, started_at TEXT NOT NULL, finished_at TEXT,
    invoice_number TEXT, vendor_key TEXT, vendor_name TEXT, invoice_date TEXT, total TEXT, currency TEXT,
    tier TEXT, outcome TEXT, reason TEXT, confidence REAL, result_json TEXT, lines_sig TEXT);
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
        half-read invoice is not paid while the original waits in the review queue."""
        return self.conn.execute(
            """SELECT r.*, p.status AS payment_status FROM runs r
               LEFT JOIN payments p ON p.trace_id = r.trace_id
               WHERE r.trace_id != ? AND r.outcome IS NOT NULL AND (
                    (r.sha256 = ?)
                 OR (r.vendor_key = ? AND ? != '' AND r.invoice_number = ?)
                 OR (r.vendor_key = ? AND ? != '' AND r.invoice_date = ? AND r.total = ? AND r.currency IS ?)
                 OR (r.vendor_key = ? AND ? != '' AND r.lines_sig = ? AND r.total = ? AND r.currency IS ?
                     AND abs(julianday(r.invoice_date) - julianday(?)) <= ?)
                 OR (r.vendor_key = '' AND r.lines_sig = ? AND r.total = ? AND r.currency IS ?))
               ORDER BY r.started_at""",
            (trace_id, sha256, vkey, vkey, invoice_number, vkey, vkey, invoice_date, total, currency, vkey, vkey, lines_sig, total,
             currency, invoice_date, RESUBMISSION_WINDOW_DAYS, lines_sig, total, currency)).fetchall()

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

    def review_queue(self) -> list[sqlite3.Row]:
        return self.conn.execute("SELECT * FROM review_queue WHERE status = 'open' ORDER BY created_at").fetchall()

    # payments ------------------------------------------------------------------------------
    def payment(self, idempotency_key: str) -> sqlite3.Row | None:
        return self.conn.execute("SELECT * FROM payments WHERE idempotency_key = ?", (idempotency_key,)).fetchone()

    def payments(self) -> list[sqlite3.Row]:
        return self.conn.execute("SELECT * FROM payments ORDER BY created_at").fetchall()
