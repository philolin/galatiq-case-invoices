"""Payment agent: idempotent, crash-safe payout through a mock bank that honors idempotency keys.

Sequence: reserve the key in the ledger (PRIMARY KEY) -> call the bank with the key -> mark sent.
A crash between steps leaves a 'pending' row; the next attempt resumes with the same key and the
bank returns the original transfer instead of paying again.
"""
from __future__ import annotations

import hashlib
import uuid
from dataclasses import dataclass
from decimal import Decimal

from .store import Ledger, now


class PaymentRefused(Exception):
    pass


@dataclass(frozen=True)
class PaymentResult:
    status: str  # sent | already_paid
    idempotency_key: str
    transfer_id: str
    amount: Decimal
    currency: str
    payee: str
    first_trace_id: str


def idempotency_key(vendor_id: str, invoice_number: str) -> str:
    """One key per vendor obligation. A revised invoice with the same number shares it by design."""
    return hashlib.sha256(f"{vendor_id}|{invoice_number.upper()}".encode()).hexdigest()[:32]


def mock_payment(ledger: Ledger, vendor: str, amount: Decimal, currency: str, idempotency_key: str) -> dict:
    """The README's mock banking API, extended with the idempotency key and currency a real one requires."""
    row = ledger.conn.execute("SELECT transfer_id FROM bank_transfers WHERE idempotency_key = ?", (idempotency_key,)).fetchone()
    if row:
        return {"status": "success", "transfer_id": row[0], "replayed": True}
    transfer_id = f"TX-{uuid.uuid4().hex[:10].upper()}"
    ledger.conn.execute("INSERT INTO bank_transfers VALUES (?, ?, ?, ?, ?, ?)",
                        (idempotency_key, vendor, str(amount), currency, transfer_id, now()))
    return {"status": "success", "transfer_id": transfer_id, "replayed": False}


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
    if existing is not None and (Decimal(existing["amount"]) != amount or existing["currency"] != currency):
        raise PaymentRefused(f"an unfinished payment for this invoice (trace {existing['trace_id']}) reserved {existing['amount']} {existing['currency']}, "
                             f"not {amount} {currency}; a human must reconcile it")
    # new payment, or a 'pending' one left by a crash: the bank dedupes on the key either way
    receipt = mock_payment(ledger, payee, amount, currency, key)
    conn.execute("UPDATE payments SET status = 'sent', confirmation = ? WHERE idempotency_key = ?", (receipt["transfer_id"], key))
    first = existing["trace_id"] if existing else trace_id
    return PaymentResult("sent", key, receipt["transfer_id"], amount, currency, payee, first)
