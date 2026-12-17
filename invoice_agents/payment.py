"""Payment agent: idempotent, crash-safe payout through a mock bank that honors idempotency keys.

Sequence: reserve the key in the ledger (PRIMARY KEY) -> call the bank with the key -> mark sent.
A crash between steps leaves a 'pending' row; the next attempt resumes with the same key and the
bank returns the original transfer instead of paying again.

Fault injection, for tests and eval/chaos.py (both read from the environment on each call):
  ACME_BANK_FAULTS  comma-separated: fail=P, timeout=P (probabilities per bank call), seed=N, and the deterministic
                    fail_first=N, timeout_first=N (the first N calls in this process). "fail" is declined before the
                    bank executes; "timeout" executes the transfer but the answer never arrives.
  ACME_BANK_ATTEMPTS, ACME_BANK_RETRY_DELAY  bank calls per payment (default 3) and the first backoff in seconds (default 0.5).
  ACME_CRASH_AT     before_bank | after_bank, optionally ':N': the process exits with status 137 at that point of the Nth
                    payment in this process (or the first one after it that gets there), as if killed.
"""
from __future__ import annotations

import hashlib
import os
import random
import time
import uuid
from dataclasses import dataclass, field
from decimal import Decimal

from .store import Ledger, now


class PaymentRefused(Exception):
    pass


class BankUnavailable(Exception):
    """The bank call did not return a confirmation. Whether it executed is unknown to the caller."""


class BankDeclined(BankUnavailable):
    pass


class BankTimeout(BankUnavailable):
    pass


class PaymentNotConfirmed(Exception):
    """The bank has not confirmed the payment under this key; the payments row stays 'pending'. A later run retries."""

    def __init__(self, key: str, why: str):
        super().__init__(why)
        self.key = key


@dataclass(frozen=True)
class PaymentResult:
    status: str  # sent | already_paid
    idempotency_key: str
    transfer_id: str
    amount: Decimal
    currency: str
    payee: str
    first_trace_id: str


@dataclass
class FaultPlan:
    fail: float = 0.0
    timeout: float = 0.0
    fail_first: int = 0
    timeout_first: int = 0
    rng: random.Random = field(default_factory=random.Random)
    calls: int = 0

    @classmethod
    def parse(cls, spec: str) -> "FaultPlan":
        kv = dict(part.split("=", 1) for part in spec.replace(" ", "").split(",") if part)
        return cls(fail=float(kv.get("fail", 0)), timeout=float(kv.get("timeout", 0)), fail_first=int(kv.get("fail_first", 0)),
                   timeout_first=int(kv.get("timeout_first", 0)), rng=random.Random(kv.get("seed")))

    def next(self) -> str | None:
        self.calls += 1
        if self.calls <= self.fail_first:
            return "fail"
        if self.calls <= self.fail_first + self.timeout_first:
            return "timeout"
        roll = self.rng.random()
        return "fail" if roll < self.fail else "timeout" if roll < self.fail + self.timeout else None


_plan: tuple[str, FaultPlan] | None = None  # (spec it was parsed from, its state in this process)
_payments_started = 0  # pay() calls in this process that reached the bank step, for ACME_CRASH_AT=point:N


def _fault() -> str | None:
    global _plan
    spec = os.environ.get("ACME_BANK_FAULTS", "")
    if not spec:
        return None
    if _plan is None or _plan[0] != spec:
        _plan = (spec, FaultPlan.parse(spec))
    return _plan[1].next()


def _crash_point(name: str) -> None:
    """Exit as if killed at `name`, during the Nth payment or the first after it that gets there."""
    point, _, nth = os.environ.get("ACME_CRASH_AT", "").partition(":")
    if point == name and _payments_started >= int(nth or 1):
        os._exit(137)


def idempotency_key(vendor_id: str, invoice_number: str) -> str:
    """One key per vendor obligation. A revised invoice with the same number shares it by design."""
    return hashlib.sha256(f"{vendor_id}|{invoice_number.upper()}".encode()).hexdigest()[:32]


def mock_payment(ledger: Ledger, vendor: str, amount: Decimal, currency: str, idempotency_key: str) -> dict:
    """The README's mock banking API, extended with the idempotency key and currency a real one requires.
    Honors ACME_BANK_FAULTS: a decline raises before executing; a timeout raises after executing."""
    fault = _fault()
    if fault == "fail":
        raise BankDeclined("the bank declined the request before executing it")
    row = ledger.conn.execute("SELECT transfer_id FROM bank_transfers WHERE idempotency_key = ?", (idempotency_key,)).fetchone()
    if row:
        receipt = {"status": "success", "transfer_id": row[0], "replayed": True}
    else:
        transfer_id = f"TX-{uuid.uuid4().hex[:10].upper()}"
        ledger.conn.execute("INSERT INTO bank_transfers VALUES (?, ?, ?, ?, ?, ?)",
                            (idempotency_key, vendor, str(amount), currency, transfer_id, now()))
        receipt = {"status": "success", "transfer_id": transfer_id, "replayed": False}
    if fault == "timeout":
        raise BankTimeout("no answer from the bank")
    return receipt


def _call_bank(ledger: Ledger, payee: str, amount: Decimal, currency: str, key: str) -> dict:
    """Same key every attempt, so a retry after a lost answer returns the original transfer."""
    attempts = int(os.environ.get("ACME_BANK_ATTEMPTS", "3"))
    delay = float(os.environ.get("ACME_BANK_RETRY_DELAY", "0.5"))
    for attempt in range(attempts):
        try:
            return mock_payment(ledger, payee, amount, currency, key)
        except BankUnavailable as e:
            last = e
            if attempt < attempts - 1:
                time.sleep(delay * 2 ** attempt)
    raise PaymentNotConfirmed(key, f"the bank did not answer {attempts} tries ({type(last).__name__})")


def _file_of(ledger: Ledger, trace_id: str) -> str | None:
    row = ledger.conn.execute("SELECT file FROM runs WHERE trace_id = ?", (trace_id,)).fetchone()
    return row[0] if row else None


def pay(ledger: Ledger, trace_id: str, vendor_id: str | None, payee: str, invoice_number: str | None,
        amount: Decimal | None, currency: str | None) -> PaymentResult:
    if not vendor_id or not invoice_number or amount is None or amount <= 0 or not currency:
        raise PaymentRefused(f"payment preconditions not met (vendor_id={vendor_id}, invoice={invoice_number}, amount={amount}, currency={currency})")
    key = idempotency_key(vendor_id, invoice_number)
    conn = ledger.conn
    conn.execute("BEGIN IMMEDIATE")
    try:
        existing = ledger.payment(key)
        if existing is None:
            conn.execute("INSERT INTO payments (idempotency_key, trace_id, vendor_id, invoice_number, amount, currency, status, created_at) "
                         "VALUES (?, ?, ?, ?, ?, ?, 'pending', ?)", (key, trace_id, vendor_id, invoice_number, str(amount), currency, now()))
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    if existing is not None and existing["status"] == "sent":
        return PaymentResult("already_paid", key, existing["confirmation"], Decimal(existing["amount"]), existing["currency"], payee, existing["trace_id"])
    if existing is not None and _file_of(ledger, existing["trace_id"]) != _file_of(ledger, trace_id):
        # A pending payment belongs to the file that reserved it; only that file resumes it. Another file for the same
        # obligation (a copy, a revision) waits, so it is then judged against the settled payment, as in a fault-free run.
        raise PaymentNotConfirmed(key, f"{_file_of(ledger, existing['trace_id']) or 'an earlier run'} reserved a payment of "
                                       f"{existing['amount']} {existing['currency']} for this invoice that the bank has not confirmed yet")
    if existing is not None and (Decimal(existing["amount"]) != amount or existing["currency"] != currency):
        raise PaymentRefused(f"an unfinished payment for this invoice (trace {existing['trace_id']}) reserved {existing['amount']} {existing['currency']}, "
                             f"not {amount} {currency}; a human must reconcile it")
    # new payment, or a 'pending' one left by a crash or an unconfirmed call: the bank dedupes on the key either way
    global _payments_started
    _payments_started += 1
    _crash_point("before_bank")
    receipt = _call_bank(ledger, payee, amount, currency, key)  # PaymentNotConfirmed leaves the row 'pending'
    _crash_point("after_bank")
    conn.execute("UPDATE payments SET status = 'sent', confirmation = ? WHERE idempotency_key = ?", (receipt["transfer_id"], key))
    first = existing["trace_id"] if existing else trace_id
    return PaymentResult("sent", key, receipt["transfer_id"], amount, currency, payee, first)
