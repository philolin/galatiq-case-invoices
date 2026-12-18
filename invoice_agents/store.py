"""SQLite access. inventory.db is read-only reference data; the state DB is the AP ledger.

The ledger holds every run, the append-only audit trail, the review queue, and payments.
Payments are keyed by an idempotency key with a PRIMARY KEY constraint, so the database itself
refuses a second payment for the same vendor invoice.
"""

from __future__ import annotations

import contextlib
import difflib
import fcntl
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
# more likely a recurring order, unless the earlier one was paid. See docs/decision-log.md.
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
        """The catalog item a printed name or part code refers to.

        Case, spacing, punctuation and a plural 's' are ignored."""
        return next((self._items[k] for k in norm.item_keys(name) if k in self._items), None)

    def items(self) -> list[CatalogItem]:
        return sorted(set(self._items.values()), key=lambda i: i.sku)

    def match_vendor(self, name: str | None) -> VendorMatch:
        key = vendor_key(name)
        if not key:
            return VendorMatch(None, None, "none", 0.0)
        best: VendorMatch = VendorMatch(None, None, "none", 0.0)
        skeleton = vendor_key(norm.latin_skeleton(name or ""))
        for vendor_id, vname, currency in self._vendors:
            score = difflib.SequenceMatcher(None, key, vendor_key(vname)).ratio()
            if score == 1.0 and norm.same_entity(name, vname):
                return VendorMatch(vendor_id, vname, "exact", 1.0, currency)
            if score == 1.0:  # same name, another legal form: 'Widgets LLC' is not 'Widgets Inc.'
                return VendorMatch(vendor_id, vname, "fuzzy", 0.99, currency)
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
    amount TEXT NOT NULL, currency TEXT NOT NULL, status TEXT NOT NULL, created_at TEXT NOT NULL, confirmation TEXT,
    file TEXT, sha256 TEXT);  -- status: pending | sent | cancelled; file and sha256 name the invoice that reserved it
CREATE TABLE IF NOT EXISTS resolutions (
    trace_id TEXT PRIMARY KEY, decision TEXT NOT NULL, by_name TEXT NOT NULL, note TEXT NOT NULL, at TEXT NOT NULL,
    amount TEXT, currency TEXT, payee TEXT, transfer_id TEXT, related_trace TEXT, second_by TEXT);
  -- decision: paid | rejected | superseded. A person's answer to a held run; the run's own decision never changes.
CREATE TABLE IF NOT EXISTS documents (
    sha256 TEXT PRIMARY KEY, name TEXT NOT NULL, bytes BLOB NOT NULL);  -- each invoice file exactly as received
CREATE TABLE IF NOT EXISTS bank_transfers (
    idempotency_key TEXT PRIMARY KEY, payee TEXT NOT NULL, amount TEXT NOT NULL, currency TEXT NOT NULL,
    transfer_id TEXT NOT NULL, executed_at TEXT NOT NULL);
CREATE TRIGGER IF NOT EXISTS audit_no_update BEFORE UPDATE ON audit_events BEGIN SELECT RAISE(ABORT, 'audit_events is \
append-only'); END;
CREATE TRIGGER IF NOT EXISTS audit_no_delete BEFORE DELETE ON audit_events BEGIN SELECT RAISE(ABORT, 'audit_events is \
append-only'); END;
"""


# Which earlier runs a check may compare against (r: a run, p: its payment, cur: the run deciding now).
# - A run counts once it is final, or once it holds a payment that is pending or sent, finished or not: that money may
#   have moved, and the run's match columns are written before the bank is called.
# - Earlier attempts at this same file (name and bytes) never count against it.
# - When this file reserved a payment on an earlier attempt, it was approved before any run that started after that
#   reservation, so those runs do not count: the retry reaches the first attempt's decision, as a fault-free run would.
_COMPARABLE = """((r.outcome IS NOT NULL AND NOT r.retryable) OR p.status IN ('pending', 'sent'))
    AND NOT (r.file = cur.file AND r.sha256 IS cur.sha256)
    AND r.started_at < COALESCE((SELECT MIN(created_at) FROM payments WHERE file = cur.file AND sha256 IS cur.sha256), \
'9999')"""
_FROM_COMPARABLE = (
    """FROM runs r LEFT JOIN payments p ON p.trace_id = r.trace_id
    JOIN (SELECT file, sha256 FROM runs WHERE trace_id = :trace_id) cur
    WHERE r.trace_id != :trace_id AND """
    + _COMPARABLE
)


class LedgerBusy(Exception):
    """Another run holds this ledger."""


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
        if "second_by" not in {r[1] for r in self.conn.execute("PRAGMA table_info(resolutions)")}:
            self.conn.execute("ALTER TABLE resolutions ADD COLUMN second_by TEXT")
        if "file" not in {r[1] for r in self.conn.execute("PRAGMA table_info(payments)")}:
            self.conn.execute("ALTER TABLE payments ADD COLUMN file TEXT")
            self.conn.execute("ALTER TABLE payments ADD COLUMN sha256 TEXT")

    @contextlib.contextmanager
    def exclusive(self, wait: float = 10.0):
        """One batch at a time per ledger. Two overlapping runs would each decide without seeing the other's
        payments in flight, and settling one run's unconfirmed payments must not touch another's live call."""
        with open(f"{self.path}.lock", "w") as lock:
            deadline = time.monotonic() + wait
            while True:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() > deadline:
                        raise LedgerBusy(f"another run is using {self.path}; try again when it finishes") from None
                    time.sleep(0.1)
            try:
                yield
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)

    # documents -----------------------------------------------------------------------------
    def keep_document(self, sha256: str, name: str, data: bytes) -> None:
        self.conn.execute("INSERT OR IGNORE INTO documents VALUES (?, ?, ?)", (sha256, name, data))

    def document(self, sha256: str) -> sqlite3.Row | None:
        return self.conn.execute("SELECT * FROM documents WHERE sha256 = ?", (sha256,)).fetchone()

    # runs ----------------------------------------------------------------------------------
    def start_run(self, trace_id: str, file: str, sha256: str | None) -> None:
        self.conn.execute(
            "INSERT INTO runs (trace_id, file, sha256, started_at) VALUES (?, ?, ?, ?)", (trace_id, file, sha256, now())
        )

    def finish_run(self, trace_id: str, **cols: Any) -> None:
        self.describe_run(trace_id, finished_at=now(), **cols)

    def describe_run(self, trace_id: str, **cols: Any) -> None:
        assignments = ", ".join(f"{k} = ?" for k in cols)
        self.conn.execute(f"UPDATE runs SET {assignments} WHERE trace_id = ?", (*cols.values(), trace_id))

    def prior_runs(
        self,
        trace_id: str,
        vkey: str,
        invoice_number: str | None,
        invoice_date: str | None,
        total: str | None,
        sha256: str | None,
        lines_sig: str | None = None,
        currency: str | None = None,
    ) -> list[sqlite3.Row]:
        """Earlier runs that look like the same obligation: same file bytes, same vendor+number,
        same vendor+date+total, same vendor+line items+total within RESUBMISSION_WINDOW_DAYS (at any distance
        when the earlier one was paid), or a vendor+number that this number extends with a suffix
        ("INV-1001-R", "INV-1001 reminder").
        An earlier run whose vendor could not be read matches on line items and total alone, so a copy of a
        half-read invoice is not paid while the original waits in the review queue.
        Which runs count at all is _COMPARABLE."""
        return self.conn.execute(
            f"""SELECT r.*, p.status AS payment_status {_FROM_COMPARABLE} AND (
                    (r.sha256 = :sha256)
                 OR (r.vendor_key = :vkey AND :vkey != '' AND r.invoice_number = :number)
                 OR (r.vendor_key = :vkey AND :vkey != '' AND r.invoice_date = :date AND r.total = :total AND \
r.currency IS :currency)
                 OR (r.vendor_key = :vkey AND :vkey != '' AND r.lines_sig = :lines AND r.total = :total AND r.currency \
IS :currency
                     AND (p.status IS NOT NULL OR abs(julianday(r.invoice_date) - julianday(:date)) <= :window))
                 OR (r.vendor_key = :vkey AND :vkey != '' AND r.invoice_number GLOB '*[0-9]*'
                     AND length(:number) > length(r.invoice_number)
                     AND substr(:number, 1, length(r.invoice_number)) = r.invoice_number
                     AND substr(:number, length(r.invoice_number) + 1, 1) NOT GLOB '[0-9]')
                 OR (r.vendor_key = '' AND r.lines_sig = :lines AND r.total = :total AND r.currency IS :currency))
               ORDER BY r.started_at""",
            {
                "trace_id": trace_id,
                "sha256": sha256,
                "vkey": vkey,
                "number": invoice_number,
                "date": invoice_date,
                "total": total,
                "currency": currency,
                "lines": lines_sig,
                "window": RESUBMISSION_WINDOW_DAYS,
            },
        ).fetchall()

    def vendor_runs_near(self, trace_id: str, vkey: str, invoice_date: str, days: int) -> list[sqlite3.Row]:
        """Comparable runs (see _COMPARABLE) for the same vendor whose invoice date is within `days` of this one."""
        return self.conn.execute(
            f"""SELECT r.* {_FROM_COMPARABLE} AND r.vendor_key = :vkey AND :vkey != ''
               AND abs(julianday(r.invoice_date) - julianday(:date)) <= :days ORDER BY r.started_at""",
            {"trace_id": trace_id, "vkey": vkey, "date": invoice_date, "days": days},
        ).fetchall()

    def decided(self, file: str, sha256: str) -> sqlite3.Row | None:
        """The final decision for these bytes under this name.

        A retryable hold is not one: the file is decided again."""
        return self.conn.execute(
            "SELECT * FROM runs WHERE file = ? AND sha256 = ? AND result_json IS NOT NULL AND NOT retryable "
            "ORDER BY started_at LIMIT 1",
            (file, sha256),
        ).fetchone()

    def runs(self) -> list[sqlite3.Row]:
        return self.conn.execute("SELECT * FROM runs ORDER BY started_at").fetchall()

    def run(self, trace_id: str) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT * FROM runs WHERE trace_id = ? OR trace_id LIKE ?", (trace_id, f"{trace_id}%")
        ).fetchone()

    # audit ---------------------------------------------------------------------------------
    def audit(self, trace_id: str, stage: str, actor: str, verdict: str, evidence: dict[str, Any]) -> None:
        seq = self.conn.execute(
            "SELECT COALESCE(MAX(seq), 0) + 1 FROM audit_events WHERE trace_id = ?", (trace_id,)
        ).fetchone()[0]
        self.conn.execute(
            "INSERT INTO audit_events VALUES (?, ?, ?, ?, ?, ?, ?)",
            (trace_id, seq, now(), stage, actor, verdict, json.dumps(evidence, default=str, sort_keys=True)),
        )

    def audit_trail(self, trace_id: str) -> list[sqlite3.Row]:
        return self.conn.execute("SELECT * FROM audit_events WHERE trace_id = ? ORDER BY seq", (trace_id,)).fetchall()

    # review queue --------------------------------------------------------------------------
    def enqueue_review(self, trace_id: str, **cols: Any) -> None:
        cols = {"trace_id": trace_id, "created_at": now(), **cols}
        self.conn.execute(
            f"INSERT OR REPLACE INTO review_queue ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
            tuple(cols.values()),
        )

    def close_retried(self, trace_id: str, file: str) -> None:
        """This run decided the file again, so the earlier retryable holds for it need no person."""
        self.conn.execute(
            "UPDATE review_queue SET status = 'retried' WHERE status = 'open' AND trace_id IN "
            "(SELECT trace_id FROM runs WHERE file = ? AND retryable AND trace_id != ?)",
            (file, trace_id),
        )

    def review_queue(self) -> list[sqlite3.Row]:
        return self.conn.execute("SELECT * FROM review_queue WHERE status = 'open' ORDER BY created_at").fetchall()

    # resolutions ---------------------------------------------------------------------------
    def run_to_resolve(self, ref: str) -> sqlite3.Row | None:
        """The run a person means by a file name (its latest run) or a trace id (or the start of one)."""
        return (
            self.conn.execute(
                "SELECT * FROM runs WHERE file = ? AND outcome IS NOT NULL ORDER BY started_at DESC LIMIT 1", (ref,)
            ).fetchone()
            or self.conn.execute("SELECT * FROM runs WHERE trace_id = ?", (ref,)).fetchone()
            or (self.run(ref) if len(ref) >= 4 else None)
        )

    def resolution(self, trace_id: str) -> sqlite3.Row | None:
        return self.conn.execute("SELECT * FROM resolutions WHERE trace_id = ?", (trace_id,)).fetchone()

    def resolutions(self) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT s.*, r.file, r.invoice_number, r.vendor_name FROM resolutions s JOIN runs r USING (trace_id) "
            "ORDER BY s.at"
        ).fetchall()

    def record_resolution(self, trace_id: str, decision: str, by: str, note: str, **cols: Any) -> None:
        """Close a held run: the resolution row, its audit event and its review-queue row. Call inside transaction()."""
        row = {"trace_id": trace_id, "decision": decision, "by_name": by, "note": note, "at": now(), **cols}
        self.conn.execute(
            f"INSERT INTO resolutions ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})", tuple(row.values())
        )
        self.audit(trace_id, "resolve", f"person:{by}", decision, {"by": by, "note": note, **cols})
        self.conn.execute("UPDATE review_queue SET status = 'resolved' WHERE trace_id = ?", (trace_id,))

    @contextlib.contextmanager
    def transaction(self):
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            yield
            self.conn.execute("COMMIT")
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise

    # payments ------------------------------------------------------------------------------
    def payment_for_trace(self, trace_id: str) -> sqlite3.Row | None:
        """The payment a run reserved or sent, if it got that far."""
        return self.conn.execute("SELECT * FROM payments WHERE trace_id = ?", (trace_id,)).fetchone()

    def sent_payment(self, file: str, sha256: str | None) -> sqlite3.Row | None:
        """The payment already sent for these bytes under this name, by this or an earlier run."""
        return self.conn.execute(
            "SELECT * FROM payments WHERE file = ? AND sha256 IS ? AND status = 'sent'", (file, sha256)
        ).fetchone()

    def payment(self, idempotency_key: str) -> sqlite3.Row | None:
        return self.conn.execute("SELECT * FROM payments WHERE idempotency_key = ?", (idempotency_key,)).fetchone()

    def payments(self) -> list[sqlite3.Row]:
        return self.conn.execute("SELECT * FROM payments ORDER BY created_at").fetchall()
